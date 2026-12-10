export interface DocumentationSource {
  id: string
  projectId: string
  applicationId: string
  repositoryId: string
  repositoryName: string
  meta?: { name?: string; description?: string }
  path: string
  manifest: string
  branch: 'main'
  revision: number
  latestBuildId: string | null
  requestedBuildId: string | null
  lastCheckedCommit: string | null
}
export interface DocumentationPage {
  id: string
  name: string
  path: string | null
  children: DocumentationPage[]
}
export interface DocumentationBuild {
  id: string
  commit: string | null
  status: 'queued' | 'running' | 'published' | 'unchanged' | 'failed' | 'superseded'
  createdAt: number
  error: string | null
  navigation: DocumentationPage[]
}
export const documentationPath = (id: string) => '/documentation/sources/' + encodeURIComponent(id)
export function flattenPages(pages: DocumentationPage[]): DocumentationPage[] {
  return pages.flatMap((p) => [...(p.path ? [p] : []), ...flattenPages(p.children)])
}
