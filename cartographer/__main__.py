import sys

args = sys.argv[1:]
if args == ["--listen-worker"]:
    from .listen import worker
    sys.exit(worker())
if "--sweep" in args:
    from .sweep_app import main  # the sweep screen
    sys.exit(main())
if {"--camera-sweep", "--security-sweep"} & set(args):
    from .sweep import main  # standard library only, no Textual needed
    sys.exit(main())

from .app import main
main()
