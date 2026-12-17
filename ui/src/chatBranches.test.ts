import { describe, expect, it } from 'vitest'
import { fork, noBranches, selectVersion, visibleTurns, type Branches } from './chatBranches'

function path(keys: string[], branches: Branches): string[] {
  return [...visibleTurns(keys, branches).values()].map(choice => choice.key)
}

describe('chat paths', () => {
  it('keeps a separate answer selection per edit, even after regenerating from an older answer', () => {
    const keys = ['original', 'follow-up', 'second', 'edit', 'edited reply', 'third']
    let state = fork(noBranches, 'original', 'answer', 'second')
    state = fork(state, 'original', 'prompt', 'edit')
    state = fork(state, 'original', 'answer', 'edited reply')
    expect(path(keys.slice(0, 5), state)).toEqual(['edited reply'])
    state = selectVersion(state, 'original', 'prompt', 0)
    expect(path(keys.slice(0, 5), state)).toEqual(['second'])
    state = selectVersion(state, 'original', 'answer', 0)
    state = fork(state, 'original', 'answer', 'third')
    expect(path(keys, state)).toEqual(['third'])
    expect(path(keys, selectVersion(state, 'original', 'answer', 0))).toEqual(['original', 'follow-up'])
    expect(path(keys, selectVersion(state, 'original', 'answer', 1))).toEqual(['second'])
    expect(path(keys, selectVersion(state, 'original', 'prompt', 1))).toEqual(['edited reply'])
  })

  it('restores only the descendants of the selected path after a history prepend', () => {
    const keys = ['older', 'start', 'old child', 'retry', 'new child', 'edit', 'grandchild']
    let state = fork(noBranches, 'start', 'answer', 'retry')
    state = fork(state, 'new child', 'prompt', 'edit')
    state = { ...state, after: new Map([['new child', 'retry'], ['grandchild', 'edit']]) }
    expect(path(keys, state)).toEqual(['older', 'retry', 'edit', 'grandchild'])
    const first = selectVersion(state, 'start', 'answer', 0)
    expect(path(keys, first)).toEqual(['older', 'start', 'old child'])
    const back = selectVersion(first, 'start', 'answer', 1)
    expect(path(keys, back)).toEqual(['older', 'retry', 'edit', 'grandchild'])
    const unedited = selectVersion(back, 'new child', 'prompt', 0)
    expect(path(keys, unedited)).toEqual(['older', 'retry', 'new child'])
    expect(path(keys, selectVersion(unedited, 'new child', 'prompt', 2))).toEqual(path(keys, unedited))
  })
})
