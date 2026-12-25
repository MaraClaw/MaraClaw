import { readFile } from 'node:fs/promises'
import { join } from 'node:path'

const FLAG = '--user-data-dir='

/** On macOS omowright gives Chromium a disposable profile of its own and refuses this flag; elsewhere `profile` is used. */
export function profileArgs(profile: string): string[] {
  return process.platform === 'darwin' ? [] : [`${FLAG}${profile}`]
}

/** The DevTools port of a browser started with `--remote-debugging-port=0`, from the profile it runs on. */
export async function devToolsPort(owned: { browserProcess: { spawnargs: string[] } }): Promise<number> {
  const argument = owned.browserProcess.spawnargs.find((value) => value.startsWith(FLAG))
  if (argument === undefined) throw new Error('The owned browser names no profile directory')
  const [port] = (await readFile(join(argument.slice(FLAG.length), 'DevToolsActivePort'), 'utf8')).split('\n')
  return Number(port)
}
