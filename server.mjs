import {Plugin} from '@opencode/plugin';
import {spawn} from 'node:child_process';
import {join, resolve} from 'node:path';
import {fileURLToPath} from 'node:url';

export default Plugin.define({
  id: 'personal.strata-autoload',
  async setup() {
    const python = join(process.env.LOCALAPPDATA, 'Strata/terminal/current/python/python.exe');
    const script = resolve(fileURLToPath(new URL('../../scripts/strata/router.py', import.meta.url)));
    await new Promise((accept, reject) => {
      const child = spawn(python, [script, '--ensure'], {
        windowsHide: true, stdio: 'ignore',
        env: {...process.env, PYTHONUTF8: '1', PYTHONNOUSERSITE: '1', PYTHONHOME: '', PYTHONPATH: ''},
      });
      child.once('error', reject);
      child.once('exit', code => code === 0 ? accept() : reject(new Error('No arrancó el coordinador de Strata; revisar startup.log.')));
    });
    // Shared across projects: closing one OpenCode session must not stop another's generation.
    // No model tools, hooks, prompt changes, or TUI contributions are registered.
  },
});
