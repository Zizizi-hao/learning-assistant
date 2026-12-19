"""Console helper for the capture API's JSON pipe."""

import sys

# Import the standalone entry point without initializing the audio mixer.
from selector import main


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        import tkinter
        from PIL import ImageTk

        print("Tcl", tkinter.Tcl().eval("info patchlevel"), ImageTk.__name__)
    else:
        main()
