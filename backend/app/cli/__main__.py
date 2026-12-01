"""``python -m app.cli``: the retired admin-creation alias. It refuses like ``python -m app.cli.create_admin``."""

from app.cli.create_admin import main

raise SystemExit(main())
