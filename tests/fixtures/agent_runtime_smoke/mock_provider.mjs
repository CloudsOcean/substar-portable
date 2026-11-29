/** Deterministic, keyless provider for the real Harness/MCP integration smoke. */
import { appendFileSync } from 'node:fs'

const { LlmAdapter } = await import(process.env.SUBSTAR_SMOKE_LLM_MODULE ?? '@deepseek-ai/dsh-llm')

class SubstarSmokeAdapter extends LlmAdapter {
  async resolveModel(provider, model) {
    return {
      provider, id: model, name: model, contextWindow: 100000,
      reasoning: { efforts: [{ id: 'high', name: 'High' }], defaultEffort: 'high' },
    }
  }

  async *stream(options) {
    const names = options.tools.map(tool => tool.name)
    const required = ['mcp__substar__read_project', 'mcp__substar__emit_review_report']
    for (const name of required) if (!names.includes(name)) throw new Error(`Missing MCP tool ${name}`)
    appendFileSync(process.env.SUBSTAR_SMOKE_SCHEMA_LOG, JSON.stringify({ tools: names }) + '\n')
    const lastUser = options.messages.findLastIndex(message => message.role === 'user')
    const results = options.messages.filter(message => message.role === 'tool')
    for (const result of results) if (result.isError) throw new Error(`MCP failed: ${JSON.stringify(result)}`)
    let name, args
    if (results.length === 0 || (results.length === 2 && options.messages.at(-1)?.role !== 'tool')) {
      name = required[0]
      args = {}
    } else if (results.length === 1) {
      const body = JSON.parse(results[0].content.filter(block => block.type === 'text').map(block => block.text).join(''))
      if (!body.rows?.[0]?.cue_id || !body.revision_id) throw new Error('Project tool returned no stable cue/revision')
      name = required[1]
      args = {
        revision_id: body.revision_id, title: 'SDK MCP smoke review', summary: 'One real project cue verified.',
        rows: [{ cue_id: body.rows[0].cue_id, category: 'integration', severity: 'info',
          issue: 'Keyless smoke finding', suggestion: 'Hello.' }],
      }
    }
    if (name) {
      const id = `substar-smoke-${lastUser}-${results.length}`
      const encoded = JSON.stringify(args)
      yield { type: 'block-start', index: 0, blockType: 'tool-call' }
      yield { type: 'tool-call-delta', index: 0, id, name, argumentsDelta: encoded }
      yield { type: 'block-end', index: 0, block: { type: 'tool-call', id, name, arguments: encoded } }
      yield { type: 'finish', reason: { kind: 'tool-calls' } }
      return
    }
    const text = `Substar MCP smoke completed; tools=${results.length}; previous_messages=${lastUser}.`
    yield { type: 'block-start', index: 0, blockType: 'text' }
    yield { type: 'text-delta', index: 0, text }
    yield { type: 'block-end', index: 0, block: { type: 'text', text } }
    yield { type: 'finish', reason: { kind: 'stop' } }
  }
}

export const name = 'substar-keyless-smoke-provider'
export const inject = ['llm', 'tools']
export function apply(ctx) {
  ctx.llm.registerAdapter(['substar-smoke'], new SubstarSmokeAdapter())
}
