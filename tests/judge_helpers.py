"""Drive the listener between synthetic utterances without advancing the collection clock."""


def settle_judge(listener):
    while listener._judging is not None:
        listener._judging.future.result(timeout=15)
        listener._poll_judge()
