import type { ExtensionAPI } from '@earendil-works/pi-coding-agent';
import { join } from 'node:path';
import { homedir } from 'node:os';

export default function (pi: ExtensionAPI) {
  pi.on('before_agent_start', async (_event, ctx) => {
    if (!ctx.hasUI) return;
    const session_id = ctx.sessionManager.getSessionId();
    const result = await pi.exec('/usr/bin/python3', ['-c',
      'import subprocess,sys; sys.exit(subprocess.run(sys.argv[1:4], input=sys.argv[4], text=True).returncode)',
      join(homedir(), '.local/bin/companion'), 'outbox', 'deliver', JSON.stringify({session_id})
    ], {timeout: 3000});
    if (result.code === 0 && result.stdout.trim()) return {message: {
      customType: 'simulator-companion', content: result.stdout.trim(), display: true
    }};
  });
}
