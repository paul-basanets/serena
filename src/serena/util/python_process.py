# SPDX-License-Identifier: GPL-3.0-or-later

import sys


def python_command(*args: str) -> list[str]:
    """
    Creates the command for running code with the current Python interpreter such that no modules are imported from the
    process' current directory. Python does that by default when using ``-c`` or ``-m``, yet the current directory is
    typically the user's project, whose files must not be executed just because they share the name of a module.

    :param args: the interpreter arguments, e.g. ``"-c"`` and the code to run
    :return: the command
    """
    return [sys.executable, "-P", *args]
