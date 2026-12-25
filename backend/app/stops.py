"""The one kind of failure whose words reach a customer."""


class RunStopped(RuntimeError):
    """The message is a full sentence for the customer. It never quotes a page, a query value or a credential."""


INTERNAL = "CrowdLens had a problem of its own and could not finish this run."
