Fixes found while testing workspaces on AWS, GCP and Azure connections end to end.

- On the web, a workspace that runs on one of your cloud connections is no longer described as running on a computer. Its card reads "on your AWS account" (or GCP, Azure, Modal) where it read "on" the name of the computer that created it. When it is not answering, its page says "This workspace runs on your AWS account and is not answering. If it is stopped, start it from the Imbue Studio desktop app." Its card no longer offers Restart workspace, which the web cannot do for it.

- On the web, a workspace the page has not checked yet reads "Checking…". It used to read as running on another computer for a few seconds on every load, even when it was shared and reachable.

- On the web, removing a workspace that does not run on Imbue Cloud now says where it is removed: "This workspace runs on your AWS account, so it is destroyed from the Imbue Studio desktop app." for one on a cloud connection, and "This workspace does not run on Imbue Cloud, so it is destroyed from the Imbue Studio desktop app on the computer that runs it." for one a computer runs. It used to say "Couldn't start removing this workspace. Try again. If this persists, report a bug." with a Try again button, which could never work.

- When adding a cloud connection fails, the message no longer starts with an unrelated warning about SSH access. Two failures have sentences of their own: keys AWS rejects ("AWS didn't accept these keys. Check the access key ID and the secret access key, then try again.") and credentials that lack a permission the setup needs, which names the permission and says to grant it or have an administrator run the one-time setup.

- In a window on the local account, the create form's compute provider list no longer offers Imbue Cloud, as its Imbue Cloud card already was not offered there. The Create from Template stepper follows the same rule.
