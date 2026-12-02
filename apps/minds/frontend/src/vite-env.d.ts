/// <reference types="vite/client" />

// The embed contract is plain JavaScript shared with the backend, which serves
// it to workspaces; src/embedContract.ts says what the front end uses of it.
declare module "*/desktop_client/static/embed_contract.js";
