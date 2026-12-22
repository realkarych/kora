import { defineConfig } from '@hey-api/openapi-ts'

export default defineConfig({
  input: './openapi/run-events.openapi.json',
  output: './src/api/generated/run-events',
  parser: {
    filters: {
      operations: { include: [
        'GET /api/v1/namespaces/{ns}/runs/{run}/events',
        'GET /api/v1/namespaces/{ns}/runs/{run}/inputs',
        'GET /api/v1/auth/current-session',
        'GET /api/v1/namespaces/{ns}/launchable-graphs',
        'GET /api/v1/namespaces/{ns}/launchable-graphs/{graph}',
        'GET /api/v1/namespaces/{ns}/launchable-graphs/{graph}/topology',
      ] },
    },
  },
  plugins: ['@hey-api/typescript', '@hey-api/sdk', '@hey-api/client-fetch'],
})
