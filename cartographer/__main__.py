import sys

args = sys.argv[1:]
if args == ["--listen-worker"]:
    from .listen import worker
    sys.exit(worker())
if args == ["--link-watchdog"]:
    from .link import watchdog
    sys.exit(watchdog())
if args[:1] == ["sweep"] or "--sweep" in args:
    from .sweep_app import main  # the sweep screen
    sys.exit(main(args[1:] if args[0] == "sweep" else args))
if args[:1] == ["update"]:
    sys.exit("Updating is done by the launcher: ./cartographer.sh update")
if {"--camera-sweep", "--security-sweep"} & set(args):
    from .sweep import main  # standard library only, no Textual needed
    sys.exit(main())

from .app import main
main()
