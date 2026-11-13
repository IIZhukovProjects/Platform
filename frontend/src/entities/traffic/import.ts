export const MAX_IMPORT_BYTES = 512 * 1024

export function validateImportSize(content: string): string | null {
  if (!content.trim()) return 'Выберите файл или вставьте конфигурацию'
  return new TextEncoder().encode(content).byteLength > MAX_IMPORT_BYTES
    ? 'Размер конфигурации превышает 512 КиБ'
    : null
}
