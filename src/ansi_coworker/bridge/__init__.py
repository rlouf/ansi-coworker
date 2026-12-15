"""Single-installation Linear agent. All credentials stay on the host."""

# The optional example is installed only by the checkout's example group.
# Never import a workflow from the guest workspace or a webhook.
try:
    import coworker_packing as specialist
except ModuleNotFoundError as error:
    if error.name != "coworker_packing":
        raise
    specialist = None
