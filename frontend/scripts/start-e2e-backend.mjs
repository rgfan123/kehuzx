import { existsSync, mkdtempSync, readdirSync, rmSync } from 'node:fs'
import { spawn, spawnSync } from 'node:child_process'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const scriptDirectory = dirname(fileURLToPath(import.meta.url))
const repositoryRoot = resolve(scriptDirectory, '..', '..')
const backendDirectory = join(repositoryRoot, 'backend')

const virtualEnvironments = readdirSync(repositoryRoot, { withFileTypes: true })
  .filter((entry) => entry.isDirectory() && entry.name.startsWith('.venv'))
  .map((entry) => entry.name)
  .sort()

const candidates = []
if (process.env.KEHUZX_E2E_PYTHON) {
  candidates.push({ command: process.env.KEHUZX_E2E_PYTHON, args: [] })
}

for (const directory of virtualEnvironments) {
  const executable = process.platform === 'win32'
    ? join(repositoryRoot, directory, 'Scripts', 'python.exe')
    : join(repositoryRoot, directory, 'bin', 'python')
  if (existsSync(executable)) candidates.push({ command: executable, args: [] })
}

if (process.platform === 'win32') {
  candidates.push(
    { command: 'py', args: ['-3.13'] },
    { command: 'py', args: ['-3.12'] },
    { command: 'py', args: ['-3.11'] },
  )
}
candidates.push({ command: 'python3', args: [] }, { command: 'python', args: [] })

const probe = [
  '-c',
  'import sys, fastapi, sqlalchemy, uvicorn; '
    + 'assert sys.version_info[:2] >= (3, 11) and sys.version_info[:2] <= (3, 13); '
    + 'print(f"{sys.version_info.major}.{sys.version_info.minor}")',
]

let selected
for (const candidate of candidates) {
  const result = spawnSync(candidate.command, [...candidate.args, ...probe], {
    cwd: backendDirectory,
    encoding: 'utf8',
  })
  if (result.status === 0) {
    selected = candidate
    process.stdout.write(`[e2e-backend] Python ${result.stdout.trim()}: ${candidate.command}\n`)
    break
  }
}

if (!selected) {
  process.stderr.write(
    '[e2e-backend] No supported Python 3.11-3.13 interpreter with backend dependencies was found. '
      + 'Create .venv from backend/requirements.txt or set KEHUZX_E2E_PYTHON.\n',
  )
  process.exit(1)
}

const temporaryDirectory = mkdtempSync(join(tmpdir(), 'kehuzx-e2e-'))
const databasePath = join(temporaryDirectory, 'customer-orders.db').replaceAll('\\', '/')
const cleanTemporaryDirectory = () => rmSync(temporaryDirectory, { recursive: true, force: true })

const backend = spawn(
  selected.command,
  [
    ...selected.args,
    '-c',
    'import sqlite3; from decimal import Decimal; '
      + 'sqlite3.register_adapter(Decimal, float); '
      + 'import uvicorn; uvicorn.run("app.main:app", host="127.0.0.1", port=8000)',
  ],
  {
    cwd: backendDirectory,
    env: {
      ...process.env,
      APP_ENVIRONMENT: 'test',
      DATABASE_URL: `sqlite:///${databasePath}`,
      SEED_DEMO: 'true',
      CORS_ORIGINS: 'http://127.0.0.1:5174',
    },
    stdio: 'inherit',
  },
)

backend.on('error', (error) => {
  process.stderr.write(`[e2e-backend] Failed to start backend: ${error.message}\n`)
  cleanTemporaryDirectory()
  process.exit(1)
})

backend.on('exit', (code, signal) => {
  if (signal) process.stderr.write(`[e2e-backend] Backend exited after signal ${signal}.\n`)
  cleanTemporaryDirectory()
  process.exit(code ?? 1)
})

for (const signal of ['SIGINT', 'SIGTERM']) {
  process.on(signal, () => backend.kill(signal))
}
