/* GPU Hub: "Claude Code" tile in JupyterLab's launcher and command palette. It opens a terminal in the current folder
 * and runs `claude` there. Hand-written module-federation container, so no Node build is needed. */
(() => {
  let scope = null;
  const shared = async name => {                       // a package JupyterLab itself already loaded
    const versions = scope[name] || {}, v = Object.keys(versions)[0];
    if (!v) throw new Error(`${name} is not shared by JupyterLab`);
    return (await versions[v].get())();
  };
  const ICON = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="16"><rect x="2" y="4" width="20" height="16" rx="3" fill="none" stroke="#757575" stroke-width="1.8"/><path d="M6 9l3.2 3L6 15" fill="none" stroke="#757575" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/><path d="M15.5 8.5v7M12.5 10.2l6 3.6M18.5 10.2l-6 3.6" stroke="#FF7300" stroke-width="1.8" stroke-linecap="round"/></svg>';
  const load = async () => {
    const [{ILauncher}, {ICommandPalette, showErrorMessage}, {LabIcon}] =
      await Promise.all(["@jupyterlab/launcher", "@jupyterlab/apputils", "@jupyterlab/ui-components"].map(shared));
    const command = "gpuhub:claude-code";
    const plugin = {
      id: "gpuhub-claude:plugin", autoStart: true, optional: [ILauncher, ICommandPalette],
      activate: (app, launcher, palette) => {
        app.commands.addCommand(command, {
          label: "Claude Code", caption: "Open Claude Code in this folder. Your login is only for this GPU Hub session.",
          icon: new LabIcon({name: "gpuhub:claude", svgstr: ICON}),
          execute: async args => {
            try {
              const session = await app.serviceManager.terminals.startNew({cwd: args.cwd || ""});
              const run = () => session.send({type: "stdin", content: ["claude\r"]});
              if (session.connectionStatus === "connected") run();
              else {
                const onStatus = (_, st) => { if (st === "connected") { session.connectionStatusChanged.disconnect(onStatus); run(); } };
                session.connectionStatusChanged.connect(onStatus);
              }
              return await app.commands.execute("terminal:open", {name: session.name});
            } catch (e) { await showErrorMessage("Claude Code didn't open", e); }
          }
        });
        launcher && launcher.add({command, category: "Other", rank: -1});
        palette && palette.addItem({command, category: "Other"});
      }
    };
    return () => ({__esModule: true, default: plugin});
  };
  window._JUPYTERLAB = window._JUPYTERLAB || {};
  window._JUPYTERLAB["gpuhub-claude"] = {
    init: s => { scope = s; },
    get: m => m === "./extension" ? load() : Promise.reject(new Error(`unknown module ${m}`))
  };
})();
