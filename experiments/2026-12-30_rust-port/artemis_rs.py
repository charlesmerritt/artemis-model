"""What the experiment's scripts call: the kernels as the pipeline runs them."""
from pipeline import leto_ca
from pipeline.native import Backend
from pipeline.s3_management.native_search import greedy_seed, search  # noqa: F401 - re-exported


def segment(*args, **kwargs):
    return leto_ca.segment(*args, **kwargs, log=lambda *_: None, backend=Backend.RUST)
