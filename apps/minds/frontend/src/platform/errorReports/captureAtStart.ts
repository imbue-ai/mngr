// The capture of the running page. The entry point imports this module
// first, so the listeners are on the window before any other module of the
// front end has run, and a failure raised while the page starts waits here
// until the reporting is started.

import { captureUncaughtErrors } from "./capture";

export const pageCapture = captureUncaughtErrors(window);
