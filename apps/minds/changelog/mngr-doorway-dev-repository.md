- The doorway repository's setup has the `dev` repository whole in the dev tier's Cloudflare account: its bucket, its token and the instance that serves it, deployed with `just deploy-doorway-dev-repository`. The production Worker's deploy needs no bucket made first, and the page no longer has a preview Worker to remove.

- The next-deployment queue, the Vault layout and the release and pool runbooks name the dev repository's own address and bucket.
