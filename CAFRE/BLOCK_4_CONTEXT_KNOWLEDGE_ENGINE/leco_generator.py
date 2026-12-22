import json
import os
import shutil
import logging
from typing import Dict, List, Optional
from pydantic import BaseModel, Field, ValidationError

try:
    import ollama
except ImportError:
    ollama = None  # type: ignore

logger = logging.getLogger(__name__)


class OllamaUnavailableError(RuntimeError):
    """Raised when Ollama LLM ontology generation is disabled, missing, or unreachable."""


def _is_ollama_enabled() -> bool:
    raw = os.environ.get("OLLAMA_ENABLED", "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


def get_ollama_status() -> Dict[str, object]:
    """Reports Ollama configuration status without performing a blocking network request."""
    enabled = _is_ollama_enabled()
    host = os.environ.get("OLLAMA_HOST", "").strip()
    model = os.environ.get("OLLAMA_MODEL", "llama3.1").strip() or "llama3.1"
    return {
        "enabled": enabled,
        "client_installed": ollama is not None,
        "host_configured": bool(host),
        "model": model,
    }


# Pydantic Schema for Ontology Validation
class CKEOntology(BaseModel):
    domain: str = Field(..., description="The name of the domain (e.g., Finance, Healthcare)")
    protected_attributes: List[str] = Field(..., description="List of attributes protected by law or ethics in this domain.")
    historical_biases: List[str] = Field(..., description="Examples of historical bias risks in this domain.")
    known_proxies: Dict[str, List[str]] = Field(..., description="Mapping of protected attributes to common proxy variables.")


class CKEGenerator:
    """
    Context Knowledge Engine (CKE) Generator.
    Autonomously generates and caches domain-specific fairness rules using a configurable Ollama LLM.
    Uses bundled/cached JSON ontologies whenever available.
    """
    def __init__(self, cache_dir: str = None, model_name: str = None):
        self.model_name = model_name or os.environ.get("OLLAMA_MODEL", "llama3.1").strip() or "llama3.1"
        self.ollama_host = os.environ.get("OLLAMA_HOST", "").strip() or None
        self.ollama_enabled = _is_ollama_enabled()

        base_dir = os.path.dirname(os.path.abspath(__file__))
        bundled_dir = os.path.join(base_dir, 'ontologies')

        if cache_dir is None:
            env_cache_dir = os.environ.get("CKE_CACHE_DIR", "").strip()
            self.cache_dir = env_cache_dir if env_cache_dir else bundled_dir
        else:
            self.cache_dir = cache_dir

        os.makedirs(self.cache_dir, exist_ok=True)

        # If using an external persistent cache dir, seed bundled ontologies that are not yet present
        if os.path.abspath(self.cache_dir) != os.path.abspath(bundled_dir) and os.path.isdir(bundled_dir):
            for fname in os.listdir(bundled_dir):
                if fname.endswith("_ontology.json"):
                    src = os.path.join(bundled_dir, fname)
                    dst = os.path.join(self.cache_dir, fname)
                    if not os.path.exists(dst):
                        try:
                            shutil.copy2(src, dst)
                        except OSError as exc:
                            logger.warning(f"Could not seed ontology '{fname}' into '{self.cache_dir}': {exc}")

    def _get_cache_path(self, domain: str) -> str:
        safe_domain = domain.lower().replace(" ", "_").replace("/", "_")
        return os.path.join(self.cache_dir, f"{safe_domain}_ontology.json")

    def _load_cached_ontology(self, domain: str) -> Optional[Dict]:
        path = self._get_cache_path(domain)
        if os.path.exists(path):
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    # Re-validate structure upon loading
                    validated = CKEOntology(**data)
                    logger.info(f"Loaded cached CKE ontology for domain: {domain}")
                    return validated.model_dump()
            except (json.JSONDecodeError, ValidationError) as e:
                logger.warning(f"Cached CKE ontology for {domain} is invalid. Regenerating. Error: {e}")
        return None

    def _generate_ontology_with_llm(self, domain: str) -> Dict:
        """
        Invokes Ollama LLM deterministically to generate the domain ontology.
        Raises OllamaUnavailableError if Ollama is disabled, missing, or unreachable.
        """
        if not self.ollama_enabled:
            raise OllamaUnavailableError(
                f"Ollama is disabled (OLLAMA_ENABLED=false); cannot dynamically generate ontology for domain '{domain}'."
            )
        if ollama is None:
            raise OllamaUnavailableError(
                "The 'ollama' Python package is not installed; dynamic ontology generation is unavailable."
            )

        logger.info(f"Generating new CKE ontology for domain: {domain} using {self.model_name}")

        prompt = f"""
You are an expert AI fairness researcher and legal compliance auditor.
Your task is to generate a comprehensive fairness ontology for the domain: "{domain}".
You MUST output ONLY a valid JSON object matching exactly this schema:
{{
    "domain": "{domain}",
    "protected_attributes": ["list", "of", "strings"],
    "historical_biases": ["list", "of", "strings describing historical bias issues"],
    "known_proxies": {{
        "protected_attribute_1": ["proxy_variable_1", "proxy_variable_2"]
    }}
}}
Output nothing else. No markdown formatting, no explanations. Just raw JSON.
"""
        try:
            client = ollama.Client(host=self.ollama_host) if self.ollama_host else ollama
            response = client.chat(
                model=self.model_name,
                messages=[{'role': 'user', 'content': prompt}],
                options={
                    'temperature': 0.0,
                    'seed': 42  # Ensure deterministic output
                }
            )
        except Exception as e:
            raise OllamaUnavailableError(
                f"Ollama server unreachable or failed for domain '{domain}': {e}"
            ) from e
        
        content = response.get('message', {}).get('content', '')
        
        # Clean up potential markdown formatting if the LLM ignores instructions
        if content.startswith("```json"):
            content = content[7:]
        if content.startswith("```"):
            content = content[3:]
        if content.endswith("```"):
            content = content[:-3]
            
        try:
            parsed_json = json.loads(content.strip())
            return parsed_json
        except json.JSONDecodeError as e:
            logger.error(f"LLM produced invalid JSON for {domain}: {content}")
            raise ValueError(f"Failed to parse LLM output as JSON: {e}")

    def get_ontology(self, domain: str) -> Dict:
        """
        Main entrypoint. Checks cache, generates if missing, validates, caches, and returns.
        """
        if not domain or domain.lower() == "unknown":
            logger.warning("Cannot generate CKE ontology for 'Unknown' domain.")
            return {}

        # 1. Check cache
        cached = self._load_cached_ontology(domain)
        if cached:
            return cached

        # 2. Invoke LLM if not cached
        raw_ontology = self._generate_ontology_with_llm(domain)

        # 3. Validation Pipeline
        try:
            validated_ontology = CKEOntology(**raw_ontology)
        except ValidationError as e:
            logger.error(f"LLM generated CKE ontology failed structural validation: {e}")
            raise ValueError(f"CKE ontology validation failed for {domain}: {e}")

        # 4. Duplicate Detection (Internal constraint checks)
        # Ensure protected attributes in known_proxies actually exist in the protected_attributes list
        for protected_attr in validated_ontology.known_proxies.keys():
            if protected_attr not in validated_ontology.protected_attributes:
                logger.warning(f"LLM generated CKE proxy for unknown attribute '{protected_attr}'. Auto-adding to protected list.")
                validated_ontology.protected_attributes.append(protected_attr)
                
        # Deduplicate lists preserving order to avoid test flakiness
        validated_ontology.protected_attributes = list(dict.fromkeys(validated_ontology.protected_attributes))

        # 5. Cache validated ontology
        final_dict = validated_ontology.model_dump()
        path = self._get_cache_path(domain)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(final_dict, f, indent=4)
            
        logger.info(f"Successfully generated and cached CKE ontology for {domain}")
        return final_dict
