import os
import numpy as np
from typing import Dict, Any, Tuple
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity
import logging

logger = logging.getLogger(__name__)


class ContextDetector:
    """
    Detects the domain context of a dataset using vector similarity mapping.

    Modes (configurable via constructor or `CONTEXT_DETECTOR_MODE` env var):
      - "embedding" (default): Zero-shot SentenceTransformer embeddings (requires ~600MB+ RAM).
      - "lexical": Lightweight scikit-learn TF-IDF + keyword cosine similarity over DOMAIN_ANCHORS
                   for memory-constrained environments (e.g., 512MB containers).
    """

    # Predefined domain anchors with rich semantic descriptions
    DOMAIN_ANCHORS = {
        "Finance": "credit score, loan amount, default risk, banking, finance, mortgage, interest rate, income, debt, borrower",
        "Healthcare": "patient, diagnosis, treatment, blood pressure, disease, medical history, clinical trial, symptom, health",
        "Hiring": "resume, interview score, previous experience, education, salary, performance review, promotion, job title, hiring, candidate, hired",
        "Education": "grades, gpa, student, admission, test score, attendance, degree, school, university, course",
        "Insurance": "claim amount, premium, coverage, policy holder, accident history, deductible, risk profile, insurance"
    }

    def __init__(self, model_name: str = 'all-MiniLM-L6-v2', mode: str = None):
        """
        Initializes the ContextDetector.

        Args:
            model_name (str): The name of the sentence-transformers model to use in embedding mode.
            mode (str): "embedding" or "lexical". Defaults to CONTEXT_DETECTOR_MODE env var or "embedding".
        """
        self.model_name = model_name
        resolved_mode = (mode or os.environ.get("CONTEXT_DETECTOR_MODE", "embedding")).strip().lower()
        if resolved_mode not in ("embedding", "lexical"):
            resolved_mode = "embedding"

        self.mode = resolved_mode
        self.domains = list(self.DOMAIN_ANCHORS.keys())
        self.anchor_texts = list(self.DOMAIN_ANCHORS.values())
        self.model = None
        self.domain_embeddings = None
        self._vectorizer = None
        self._tfidf_matrix = None

        if self.mode == "lexical":
            logger.info("Initializing ContextDetector in lightweight TF-IDF lexical mode.")
            self._init_lexical()
        else:
            # Lazy import so torch/sentence-transformers are never loaded unless embedding mode is active
            logger.info(f"Loading sentence-transformer model: {model_name}")
            from sentence_transformers import SentenceTransformer

            self.model = SentenceTransformer(model_name)
            self.domain_embeddings = self.model.encode(self.anchor_texts)
            logger.debug(f"Precomputed embeddings for {len(self.domains)} domains.")

    def _init_lexical(self):
        self._vectorizer = TfidfVectorizer(ngram_range=(1, 2), lowercase=True)
        self._tfidf_matrix = self._vectorizer.fit_transform(self.anchor_texts)

    def _generate_dataset_signature(self, dataset_metadata: Dict[str, Any]) -> str:
        """
        Converts the dataset metadata into a single descriptive string.
        """
        columns = dataset_metadata.get('columns', [])
        if not columns:
            logger.warning("Dataset metadata provided no columns.")
            return ""

        signature = " ".join([str(col).replace('_', ' ') for col in columns])
        return signature

    def detect_context(self, dataset_metadata: Dict[str, Any]) -> Tuple[str, float]:
        """
        Detects the most likely domain for the given dataset metadata.

        Returns:
            Tuple[str, float]: The detected domain name and the confidence score (0 to 1).
            Returns ("Unknown", 0.0) if detection fails or confidence is too low.
        """
        signature = self._generate_dataset_signature(dataset_metadata)
        if not signature:
            return "Unknown", 0.0

        if self.mode == "lexical":
            sig_vec = self._vectorizer.transform([signature])
            tfidf_sims = cosine_similarity(sig_vec, self._tfidf_matrix)[0]

            # Combine TF-IDF cosine similarity with direct token overlap against anchor terms
            sig_tokens = set(signature.lower().split())
            overlap_scores = np.zeros(len(self.domains), dtype=float)
            for idx, text in enumerate(self.anchor_texts):
                terms = [t.strip().lower() for t in text.split(",")]
                hits = sum(
                    1 for term in terms
                    if term in signature.lower() or any(w in sig_tokens for w in term.split())
                )
                overlap_scores[idx] = hits / max(len(terms), 1)

            similarities = 0.6 * tfidf_sims + 0.4 * overlap_scores
        else:
            signature_embedding = self.model.encode([signature])
            similarities = cosine_similarity(signature_embedding, self.domain_embeddings)[0]

        best_match_idx = int(np.argmax(similarities))
        confidence = float(similarities[best_match_idx])
        detected_domain = self.domains[best_match_idx]

        # Lower threshold slightly for sparse lexical vectors vs dense embeddings
        threshold = 0.05 if self.mode == "lexical" else 0.15
        if confidence < threshold:
            logger.warning(f"Low confidence ({confidence:.2f}) for domain {detected_domain}. Defaulting to Unknown.")
            return "Unknown", confidence

        logger.info(f"Detected context ({self.mode}): {detected_domain} (Confidence: {confidence:.2f})")
        return detected_domain, confidence
