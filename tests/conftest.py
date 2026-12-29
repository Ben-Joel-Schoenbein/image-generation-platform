import os
import tempfile


def pytest_configure(config):
    if os.name != "nt":
        return

    # Keep pytest and unittest files on the same local volume as the checkout.
    workspace = tempfile.TemporaryDirectory(dir=config.rootpath, prefix=".test-")
    previous = tempfile.tempdir
    tempfile.tempdir = workspace.name

    def restore_tempdir():
        tempfile.tempdir = previous
        workspace.cleanup()

    config.add_cleanup(restore_tempdir)
