"""Optional FAISS acceleration for an already filtered set of unit vectors."""

import numpy as np

try:
    import faiss
except (ImportError, OSError):
    faiss = None


def similarities(vectors: np.ndarray, query: np.ndarray) -> np.ndarray:
    """Return cosine similarities in input order. No model or database state is cached."""
    if not hasattr(faiss, "fvec_inner_products_ny"):
        return np.einsum("ij,j->i", vectors, query)
    scores = np.empty(len(vectors), dtype=np.float32)
    faiss.fvec_inner_products_ny(faiss.swig_ptr(scores), faiss.swig_ptr(query),
                                faiss.swig_ptr(vectors), query.size, len(vectors))
    return scores
