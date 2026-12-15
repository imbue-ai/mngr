ty 1.0 renamed several rules, so `ty: ignore` comments use the new names (`incompatible-attribute-override`, `incompatible-method-override`, and, in `scripts/visual_diff.py`, `lost-keyword-for-regular-parameter`). The suppression on the WebDAV `wsgi_app` mount is removed, since ty 1.0 no longer reports that assignment. Type-checker-only; behavior is unchanged.

The desktop app's bundled Python project (`electron/pyproject`) drops its `certifi` exception to the 14-day cooldown, which has admitted certifi 2026.10.19 since 2026-11-03.

It also drops its `paramiko==5.0.1` override: the window now admits pyinfra 3.11, which allows paramiko 5 itself. A packaged build relocks this project from scratch and already resolves pyinfra 3.11.2 with paramiko 5.0.1, so what ships is unchanged; the committed lock moves pyinfra from 3.7 to 3.11.2.
