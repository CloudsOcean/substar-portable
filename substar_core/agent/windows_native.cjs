"use strict";
const path = require("node:path");

// The packaged Node runtime resolves this addon inside its virtual snapshot.
// LoadLibrary requires a real file. Limit the mapping to this exact addon.
const dlopen = process.dlopen;
process.dlopen = function (module, filename, ...options) {
  const virtualPath = String(filename).replaceAll("\\", "/").toLowerCase();
  if (virtualPath.endsWith("/snapshot/node/node_modules/@koromix/koffi-win32-x64/win32_x64/koffi.node")) {
    filename = path.join(__dirname, "koffi.node");
  }
  return dlopen.call(this, module, filename, ...options);
};
