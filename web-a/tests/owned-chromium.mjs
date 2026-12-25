import { readFile } from 'node:fs/promises'
import { join } from 'node:path'

const FLAG = '--user-data-dir='

/** On macOS omowright gives Chromium a disposable profile of its own and refuses this flag; elsewhere `profile` is used. */
export function profileArgs(profile) {
  return process.platform === 'darwin' ? [] : [`${FLAG}${profile}`]
}

/** The DevTools port of a browser started with `--remote-debugging-port=0`, from the profile it runs on. */
export async function devToolsPort(owned) {
  const profile = owned.browserProcess.spawnargs.find((argument) => argument.startsWith(FLAG)).slice(FLAG.length)
  const [port] = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')
  return Number(port)
}