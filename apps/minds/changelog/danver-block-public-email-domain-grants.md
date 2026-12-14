- The share panel refuses a grant to everyone at about 900 more domains where anyone can get an address: widely used free email providers around the world (`hotmail.co.uk`, `mail.ru`, `seznam.cz`, `docomo.ne.jp`) and private relay and alias services (`duck.com`, `mozmail.com`, `simplelogin.com`, `passmail.net`). The list comes from two open-source projects. A person at one of these domains can still be granted by their own address.

- A domain grant already saved at one of these domains stays in the workspace's grants, but the workspace is no longer listed to the people that grant alone names.

- The web's copy of the list (`frontend/public-email-domains.json`) grows from under 1 KB to 16 KB, 4 KB gzipped, and the desktop's workspace options carry the same list.
