import { Database, HardDrive, KeyRound, PackageOpen, type LucideIcon } from 'lucide-react'

const icons: Record<string, LucideIcon> = {
  postgresql: Database,
  'postgresql-database': Database,
  s3: PackageOpen,
  's3-bucket': PackageOpen,
  kv: KeyRound,
  'kv-namespace': KeyRound,
}

export function DataKindIcon({ kind, size = 16 }: { kind?: string; size?: number }) {
  const Icon = kind && Object.hasOwn(icons, kind) ? icons[kind] : HardDrive
  return <Icon size={size} aria-hidden="true" />
}
