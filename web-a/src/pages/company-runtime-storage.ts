import type { CompanyRuntimeAgentOut } from '../lib/engine-contracts.generated.ts'
import { formatBytes, formatRatio, type Formatters, type NumberFormatter } from '../lib/resource-pressure-format.ts'

export type ManagedStorage = NonNullable<CompanyRuntimeAgentOut['managed_storage']>
export type ManagedStorageKind = 'local' | 'charged' | 'pending' | 'unknown'
export type ManagedStorageField = { readonly key: ManagedStorageKind; readonly label: string; readonly value: string }

/** Sizes under 1 MiB read in bytes, so a few bytes never round to "0 MiB". */
export function formatStorageBytes(value: number, number: NumberFormatter): string {
  return value < 1024 ** 2 ? `${number(value)} B` : formatBytes(value, number)
}

/**
 * The managed (S3/GCS) charges of one agent, apart from its soft workspace usage. `null` is local storage; a managed
 * agent with nothing pending reads as zeros. Pending keys are in flight and unknown keys have an explicitly unknown
 * outcome; the engine counts them apart, so the pending line adds them once and the unknown line is its subset. The
 * share is left out when nothing is charged, so no division by zero reaches the screen.
 */
export function managedStorageFields(storage: ManagedStorage | null, { t, number }: Pick<Formatters, 't' | 'number'>): readonly ManagedStorageField[] {
  if (storage === null) return [{ key: 'local', label: t('Managed storage'), value: t('Local storage') }]
  const bytes = (value: number) => formatStorageBytes(value, number)
  const keys = (count: number) => t(count === 1 ? '{count} key' : '{count} keys', { count: number(count) })
  const affectedBytes = storage.pending_bytes + storage.unknown_bytes
  const affectedKeys = storage.pending_keys + storage.unknown_keys
  const counts = { bytes: bytes(affectedBytes), total: bytes(storage.charged_bytes), keys: keys(affectedKeys) }
  const pending = affectedKeys === 0 ? t('None')
    : storage.charged_bytes > 0 ? t('{bytes} of {total} charged ({share}) on {keys}', { ...counts, share: formatRatio(affectedBytes / storage.charged_bytes, number) })
      : t('{bytes} of {total} charged on {keys}', counts)
  return [
    { key: 'charged', label: t('Managed storage charged'), value: counts.total },
    { key: 'pending', label: t('Pending storage charges'), value: pending },
    { key: 'unknown', label: t('Of which unknown outcome'), value: storage.unknown_keys === 0 ? t('None') : t('{bytes} on {keys}', { bytes: bytes(storage.unknown_bytes), keys: keys(storage.unknown_keys) }) },
  ]
}
