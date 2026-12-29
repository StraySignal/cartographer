import sys

if {"--camera-sweep", "--security-sweep"} & set(sys.argv[1:]):
    from .sweep import main  # standard library only, no Textual needed
    sys.exit(main())

from .app import main
main()
