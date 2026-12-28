import { fileURLToPath } from 'node:url'
import coverageV8 from '@vitest/coverage-v8'
import { normalizePath } from 'vite'
import type { BaseCoverageProvider } from 'vitest/coverage'
import type { CoverageProvider, CoverageProviderModule, ResolvedCoverageOptions } from 'vitest/node'

type V8Provider = CoverageProvider & Pick<
  BaseCoverageProvider<ResolvedCoverageOptions<'v8'>>, 'createUncoveredFileTransformer'
>

const coverage: CoverageProviderModule = {
  ...coverageV8,
  async getProvider() {
    const provider = await coverageV8.getProvider() as V8Provider
    const createTransformer = provider.createUncoveredFileTransformer.bind(provider)
    // Vitest 3 列出未覆盖文件时保留了 URL 转义，转换器匹配的是实际项目路径。
    provider.createUncoveredFileTransformer = (context) => {
      const transform = createTransformer(context)
      return (filename) => transform(normalizePath(fileURLToPath(`file://${filename}`)))
    }
    return provider
  },
}

export default coverage
