// The prototype's entry: boot the chosen scenario, then start the app exactly
// as the desktop's entry does, with the picker floating over it.

import m from "mithril";
import { getAppContext } from "../app-context";
import { bootPrototype } from "../platform/current.prototype";
import { ScenarioPicker } from "./ScenarioPicker";

const boot = bootPrototype();
// The app's entry reads the bootstrap and the shell's surface as it runs, so
// it is loaded only once they are in place.
await import("../index");
await boot.shown.afterStart?.(getAppContext());
m.redraw();
const pickerRoot = document.getElementById("prototype-picker");
if (pickerRoot !== null) m.mount(pickerRoot, { view: () => m(ScenarioPicker, { boot }) });
