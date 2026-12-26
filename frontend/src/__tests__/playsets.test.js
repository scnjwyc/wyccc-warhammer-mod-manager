// @vitest-environment jsdom

import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const { invokeMock } = vi.hoisted(() => ({ invokeMock: vi.fn() }))

vi.mock('../bridge', () => ({ invoke: invokeMock }))

import { useAppStore } from '../store'

const defaultPlayset = {
  id: 'default',
  name: '默认',
  is_default: true,
  mod_ids: ['a', 'b'],
}

describe('playset state', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    invokeMock.mockReset()
  })

  it('persists the configured MOD type order', async () => {
    invokeMock.mockResolvedValue({
      items: [
        { id: 'custom:audio', name: '音效', built_in: false },
        { id: 'ui', name: 'UI', built_in: true },
      ],
    })
    const store = useAppStore()
    store.modTypes = [
      { id: 'ui', name: 'UI', built_in: true },
      { id: 'custom:audio', name: '音效', built_in: false },
    ]

    await store.reorderModTypes(['custom:audio', 'ui'])

    expect(invokeMock).toHaveBeenCalledWith('reorder_mod_types', ['custom:audio', 'ui'])
    expect(store.modTypes.map(item => item.id)).toEqual(['custom:audio', 'ui'])
  })

  it('persists rapid enable and reorder operations to the current playset in order', async () => {
    let saveCount = 0
    invokeMock.mockImplementation(async (method, playsetId, modIds) => {
      if (method === 'save_load_order') {
        saveCount += 1
        return { order_token: `token-${saveCount}`, backup: null }
      }
      expect(method).toBe('update_playset')
      return {
        playset: { ...defaultPlayset, mod_ids: [...modIds] },
        playsets: [{ ...defaultPlayset, mod_ids: [...modIds] }],
        current_playset: { ...defaultPlayset, mod_ids: [...modIds] },
      }
    })
    const store = useAppStore()
    store.playsets = [defaultPlayset]
    store.currentPlaysetId = 'default'
    store.activeIds = ['a', 'b']
    store.mods = [
      { id: 'a', pack_name: 'a.pack' },
      { id: 'b', pack_name: 'b.pack' },
      { id: 'c', pack_name: 'c.pack' },
    ]

    store.enable('c')
    store.reorder('c', 'a')
    await store.flushPlaysetUpdates()

    expect(store.activeIds).toEqual(['c', 'a', 'b'])
    expect(invokeMock.mock.calls).toEqual([
      ['update_playset', 'default', ['a', 'b', 'c']],
      ['save_load_order', ['a', 'b', 'c'], 'missing'],
      ['update_playset', 'default', ['c', 'a', 'b']],
      ['save_load_order', ['c', 'a', 'b'], 'token-1'],
    ])
    expect(store.dirty).toBe(false)
  })

  it('undoes enabled-list changes in order and saves the restored playset', async () => {
    let saveCount = 0
    invokeMock.mockImplementation(async (method, playsetId, modIds) => {
      if (method === 'save_load_order') {
        saveCount += 1
        return { order_token: `token-${saveCount}`, backup: null }
      }
      expect(method).toBe('update_playset')
      return {
        playset: { ...defaultPlayset, mod_ids: [...modIds] },
        playsets: [{ ...defaultPlayset, mod_ids: [...modIds] }],
        current_playset: { ...defaultPlayset, mod_ids: [...modIds] },
      }
    })
    const store = useAppStore()
    store.playsets = [defaultPlayset]
    store.currentPlaysetId = 'default'
    store.activeIds = ['a', 'b']
    store.mods = ['a', 'b', 'c'].map(id => ({ id, pack_name: `${id}.pack` }))

    store.enable('c')
    store.reorder('c', 'a')
    expect(store.activeIds).toEqual(['c', 'a', 'b'])
    expect(store.canUndoListChange).toBe(true)

    await store.undoListChange()
    expect(store.activeIds).toEqual(['a', 'b', 'c'])
    await store.undoListChange()
    expect(store.activeIds).toEqual(['a', 'b'])
    expect(store.canUndoListChange).toBe(false)
    await store.flushPlaysetUpdates()

    expect(invokeMock.mock.calls).toEqual([
      ['update_playset', 'default', ['a', 'b', 'c']],
      ['save_load_order', ['a', 'b', 'c'], 'missing'],
      ['update_playset', 'default', ['c', 'a', 'b']],
      ['save_load_order', ['c', 'a', 'b'], 'token-1'],
      ['update_playset', 'default', ['a', 'b', 'c']],
      ['save_load_order', ['a', 'b', 'c'], 'token-2'],
      ['update_playset', 'default', ['a', 'b']],
      ['save_load_order', ['a', 'b'], 'token-3'],
    ])
  })

  it('keeps list undo history independent for each playset and restores inactive ordering locally', async () => {
    const other = { id: 'other', name: 'Other', mod_ids: ['b'] }
    const store = useAppStore()
    store.settings = { selected_game: 'warhammer3' }
    store.mods = ['a', 'b', 'c'].map(id => ({ id, pack_name: `${id}.pack` }))
    store.playsets = [defaultPlayset, other]
    store.currentPlaysetId = 'default'
    store.activeIds = ['a']
    store.inactiveOrderIds = ['a', 'b', 'c']

    store.reorderInactiveMany(['c'], 'b', 'c', ['b', 'c'], 'before')
    expect(store.inactiveMods.map(mod => mod.id)).toEqual(['c', 'b'])
    expect(store.canUndoListChange).toBe(true)

    store.currentPlaysetId = 'other'
    store.activeIds = ['b']
    expect(store.canUndoListChange).toBe(false)

    store.currentPlaysetId = 'default'
    store.activeIds = ['a']
    await store.undoListChange()
    expect(store.inactiveMods.map(mod => mod.id)).toEqual(['b', 'c'])
  })

  it('flushes current changes before switching and loads the selected playset', async () => {
    const other = {
      id: 'other',
      name: '战役',
      is_default: false,
      mod_ids: ['b'],
    }
    invokeMock.mockImplementation(async method => {
      if (method === 'update_playset') {
        return {
          playset: { ...defaultPlayset, mod_ids: ['a'] },
          playsets: [{ ...defaultPlayset, mod_ids: ['a'] }, other],
          current_playset: { ...defaultPlayset, mod_ids: ['a'] },
        }
      }
      if (method === 'switch_playset') {
        return {
          playsets: [defaultPlayset, other],
          current_playset: other,
          ordered_mod_ids: ['b'],
          missing_mod_ids: [],
        }
      }
      if (method === 'save_load_order') {
        return { order_token: 'saved-token', backup: null }
      }
      throw new Error(`unexpected method: ${method}`)
    })
    const store = useAppStore()
    store.playsets = [defaultPlayset, other]
    store.currentPlaysetId = 'default'
    store.activeIds = ['a', 'b']

    store.disable('b')
    await store.switchPlayset('other')
    await store.flushPlaysetUpdates()

    expect(invokeMock.mock.calls.map(call => call[0])).toEqual([
      'update_playset',
      'save_load_order',
      'switch_playset',
      'update_playset',
      'save_load_order',
    ])
    expect(store.currentPlaysetId).toBe('other')
    expect(store.activeIds).toEqual(['b'])
    expect(store.dirty).toBe(false)
  })

  it('uses the selected playset to decide whether hidden MODs are displayed', async () => {
    const defaultWithHiddenMods = { ...defaultPlayset, show_hidden_mods: false }
    const other = {
      id: 'other',
      name: 'Visible hidden MODs',
      is_default: false,
      mod_ids: ['b'],
      show_hidden_mods: false,
    }
    invokeMock.mockResolvedValue({
      playsets: [{ ...defaultWithHiddenMods, show_hidden_mods: true }, other],
      current_playset: { ...defaultWithHiddenMods, show_hidden_mods: true },
      ordered_mod_ids: ['a', 'b'],
      missing_mod_ids: [],
    })
    const store = useAppStore()
    store.playsets = [defaultWithHiddenMods, other]
    store.currentPlaysetId = 'default'
    store.activeIds = ['a', 'b']

    expect(store.showHidden).toBe(false)
    await store.setCurrentPlaysetShowHiddenMods(true)

    expect(invokeMock).toHaveBeenCalledWith('set_playset_show_hidden_mods', true)
    expect(store.showHidden).toBe(true)

    store.currentPlaysetId = 'other'
    expect(store.showHidden).toBe(false)
  })

  it('refreshes MOD hidden flags when the current playset changes', () => {
    const store = useAppStore()
    const first = { ...defaultPlayset, hidden_mod_ids: ['a'] }
    const other = { id: 'other', name: 'Other', mod_ids: ['b'], hidden_mod_ids: ['b'] }
    store.mods = [
      { id: 'a', pack_name: 'a.pack', hidden: false },
      { id: 'b', pack_name: 'b.pack', hidden: false },
    ]

    store.applyPlaysetPayload({
      playsets: [first, other],
      current_playset: first,
      ordered_mod_ids: ['a'],
      missing_mod_ids: [],
    })
    expect(store.mods.map(mod => [mod.id, mod.hidden])).toEqual([['a', true], ['b', false]])

    store.applyPlaysetPayload({
      playsets: [first, other],
      current_playset: other,
      ordered_mod_ids: ['b'],
      missing_mod_ids: [],
    })
    expect(store.mods.map(mod => [mod.id, mod.hidden])).toEqual([['a', false], ['b', true]])
  })

  it('imports directly into the current playset and clears its previous missing entries', async () => {
    const imported = {
      ...defaultPlayset,
      mod_ids: ['b'],
    }
    invokeMock.mockImplementation(async method => {
      if (method === 'import_share') {
        return {
          playsets: [imported],
          current_playset: imported,
          ordered_mod_ids: ['b'],
          missing_mod_ids: [],
          missing: [],
        }
      }
      if (method === 'update_playset') {
        return { playsets: [imported], current_playset: imported }
      }
      if (method === 'save_load_order') {
        return { order_token: 'saved-token', backup: null }
      }
      throw new Error(`unexpected method: ${method}`)
    })
    const store = useAppStore()
    store.playsets = [defaultPlayset]
    store.currentPlaysetId = 'default'
    store.activeIds = ['a']
    store.missingEnabledIds = ['not-installed']

    await store.importShare('share-code')
    await store.flushPlaysetUpdates()

    expect(invokeMock).toHaveBeenCalledWith('import_share', 'share-code')
    expect(store.currentPlaysetId).toBe('default')
    expect(store.activeIds).toEqual(['b'])
    expect(store.missingEnabledIds).toEqual([])
    expect(store.dirty).toBe(false)
    expect(invokeMock.mock.calls.map(call => call[0])).toEqual([
      'import_share',
      'update_playset',
      'save_load_order',
    ])
  })

  it('keeps pending Workshop entries in their imported position while active mods move', () => {
    const store = useAppStore()
    const pending = 'pending:steam:123:shared.pack'
    store.playsets = [{ ...defaultPlayset, mod_ids: ['a', pending, 'b'] }]
    store.currentPlaysetId = 'default'
    store.activeIds = ['b', 'a']
    store.missingEnabledIds = [pending]

    expect(store.playsetOrderSnapshot()).toEqual(['b', pending, 'a'])
  })

  it('activates each downloaded collection MOD in its reserved collection position', async () => {
    const pending = 'pending:steam:456:'
    invokeMock.mockImplementation(async method => {
      expect(method).toBe('scan_mods')
      return {
        mods: [
          { id: 'installed-id', pack_name: 'installed.pack' },
          { id: 'downloaded-id', pack_name: 'downloaded.pack', workshop_id: '456' },
        ],
        enabled_order: ['installed-id', 'downloaded-id'],
        missing_enabled_ids: [],
        order_token: 'fresh-token',
        warnings: [],
        playsets: [{ ...defaultPlayset, mod_ids: ['installed-id', 'downloaded-id'] }],
        current_playset: { ...defaultPlayset, mod_ids: ['installed-id', 'downloaded-id'] },
      }
    })
    const store = useAppStore()
    store.playsets = [{ ...defaultPlayset, mod_ids: ['installed-id', pending] }]
    store.currentPlaysetId = 'default'
    store.activeIds = ['installed-id']
    store.missingEnabledIds = [pending]
    store.dirty = true
    store.workshopImportSync = { playsetId: 'default', pendingWorkshopIds: ['456'] }
    store.recordCurrentPlaysetChange = vi.fn(() => Promise.resolve())

    await store.refreshWorkshopImportDownloads()

    expect(store.activeIds).toEqual(['installed-id', 'downloaded-id'])
    expect(store.missingEnabledIds).toEqual([])
    expect(store.workshopImportSync).toBeNull()
    expect(store.recordCurrentPlaysetChange).toHaveBeenCalledOnce()
  })

  it('reorders a batch as one group while preserving the selected order', () => {
    const store = useAppStore()
    store.activeIds = ['a', 'b', 'c', 'd', 'e']
    store.recordCurrentPlaysetChange = vi.fn()

    store.reorderMany(['b', 'c'], 'e', 'b')
    expect(store.activeIds).toEqual(['a', 'd', 'e', 'b', 'c'])

    store.reorderMany(['b', 'c'], 'a', 'c')
    expect(store.activeIds).toEqual(['b', 'c', 'a', 'd', 'e'])

    store.reorderMany(['b', 'c'], 'b', 'b')
    expect(store.activeIds).toEqual(['b', 'c', 'a', 'd', 'e'])
    expect(store.recordCurrentPlaysetChange).toHaveBeenCalledTimes(2)
  })

  it('scans for shared Workshop downloads and saves their enabled order without a manual refresh', async () => {
    const store = useAppStore()
    const pending = 'pending:steam:123:downloaded.pack'
    const imported = { ...defaultPlayset, mod_ids: ['a', pending, 'b'] }
    const installed = { ...defaultPlayset, mod_ids: ['a', 'downloaded', 'b'] }
    const mods = [{ id: 'a' }, { id: 'b' }]
    const downloadedMod = { id: 'downloaded', pack_name: 'downloaded.pack', workshop_id: '123', source: 'workshop' }
    let downloadFinished = false
    invokeMock.mockImplementation(async (method, _playsetId, modIds) => {
      if (method === 'import_share') return {
        playsets: [imported], current_playset: imported, ordered_mod_ids: ['a', 'b'],
        missing_mod_ids: [pending], pending_workshop_ids: ['123'],
      }
      if (method === 'scan_mods') return downloadFinished ? {
        mods: [...mods, downloadedMod], enabled_order: installed.mod_ids, missing_enabled_ids: [],
        playsets: [installed], current_playset: installed, order_token: 'scan-token',
      } : {
        mods, enabled_order: ['a', 'b'], missing_enabled_ids: [pending],
        playsets: [imported], current_playset: imported, order_token: 'scan-token',
      }
      if (method === 'update_playset') return { playsets: [{ ...defaultPlayset, mod_ids: modIds }] }
      if (method === 'save_load_order') return { order_token: 'saved-token' }
      if (method === 'get_mod_preview') return { url: '' }
      throw new Error(`unexpected method: ${method}`)
    })
    store.settings = { live_mod_detection: false, fetch_workshop_metadata: false }
    store.mods = mods
    store.playsets = [defaultPlayset]
    store.currentPlaysetId = 'default'
    vi.spyOn(store, 'loadThumbnails').mockResolvedValue()

    vi.useFakeTimers()
    try {
      await store.importShare('share-code')
      await store.flushPlaysetUpdates()
      expect(store.currentPlayset.mod_ids).toEqual(imported.mod_ids)
      expect(invokeMock).toHaveBeenCalledWith('save_load_order', imported.mod_ids, 'missing')
      await vi.advanceTimersByTimeAsync(4_000)
      expect(store.activeIds).toEqual(['a', 'b'])
      expect(invokeMock).toHaveBeenCalledWith('scan_mods', false)

      downloadFinished = true
      await vi.advanceTimersByTimeAsync(4_000)
      await store.flushPlaysetUpdates()
      expect(store.activeIds).toEqual(installed.mod_ids)
      expect(store.missingEnabledIds).toEqual([])
      expect(invokeMock).toHaveBeenCalledWith('save_load_order', installed.mod_ids, 'scan-token')

      await vi.advanceTimersByTimeAsync(4_000)
      expect(invokeMock.mock.calls.filter(([method]) => method === 'scan_mods')).toHaveLength(2)
    } finally {
      store.beginGameContextChange()
      vi.useRealTimers()
    }
  })

  it('adds MODs to other playsets without altering the active list or writing load order', async () => {
    const otherA = { id: 'other-a', name: '战役A', is_default: false, mod_ids: [] }
    const otherB = { id: 'other-b', name: '战役B', is_default: false, mod_ids: ['a'] }
    invokeMock.mockResolvedValue({
      game_id: 'warhammer3',
      playsets: [
        defaultPlayset,
        { ...otherA, mod_ids: ['a', 'c'] },
        { ...otherB, mod_ids: ['a', 'c'] },
      ],
      current_playset: defaultPlayset,
      ordered_mod_ids: ['a', 'b'],
      missing_mod_ids: [],
      mod_count: 2,
      updated_playset_ids: ['other-a', 'other-b'],
      unchanged_playset_ids: [],
      added_entries_count: 3,
      current_playset_changed: false,
    })

    const store = useAppStore()
    store.settings = { selected_game: 'warhammer3' }
    store.playsets = [defaultPlayset, otherA, otherB]
    store.currentPlaysetId = 'default'
    store.activeIds = ['a', 'b']

    await store.addModsToPlaysets(['a', 'c'], ['other-a', 'other-b'])

    expect(invokeMock).toHaveBeenCalledTimes(1)
    expect(invokeMock).toHaveBeenCalledWith('add_mods_to_playsets', ['a', 'c'], ['other-a', 'other-b'], 'warhammer3')
    expect(store.activeIds).toEqual(['a', 'b'])
    expect(store.playsets.find(item => item.id === 'other-a').mod_ids).toEqual(['a', 'c'])
    expect(store.toast.type).toBe('success')
  })

  it('updates current activeIds, records undo history, and saves load order when current playset is included', async () => {
    const other = { id: 'other', name: '战役', is_default: false, mod_ids: [] }
    invokeMock.mockImplementation(async (method, ...args) => {
      if (method === 'add_mods_to_playsets') {
        return {
          game_id: 'warhammer3',
          playsets: [
            { ...defaultPlayset, mod_ids: ['a', 'b', 'c'] },
            { ...other, mod_ids: ['c'] },
          ],
          current_playset: { ...defaultPlayset, mod_ids: ['a', 'b', 'c'] },
          ordered_mod_ids: ['a', 'b', 'c'],
          missing_mod_ids: [],
          mod_count: 1,
          updated_playset_ids: ['default', 'other'],
          unchanged_playset_ids: [],
          added_entries_count: 2,
          current_playset_changed: true,
        }
      }
      if (method === 'update_playset') {
        const [, modIds] = args
        return {
          playsets: [{ ...defaultPlayset, mod_ids: modIds }, { ...other, mod_ids: ['c'] }],
          current_playset: { ...defaultPlayset, mod_ids: modIds },
        }
      }
      if (method === 'save_load_order') return { order_token: 'saved-token', backup: null }
      throw new Error(`unexpected method: ${method}`)
    })

    const store = useAppStore()
    store.settings = { selected_game: 'warhammer3' }
    store.mods = ['a', 'b', 'c'].map(id => ({ id, pack_name: `${id}.pack` }))
    store.playsets = [defaultPlayset, other]
    store.currentPlaysetId = 'default'
    store.activeIds = ['a', 'b']

    await store.addModsToPlaysets(['c'], ['default', 'other'])
    await store.flushPlaysetUpdates()

    expect(store.activeIds).toEqual(['a', 'b', 'c'])
    expect(store.canUndoListChange).toBe(true)
    expect(invokeMock.mock.calls.map(call => call[0])).toEqual([
      'add_mods_to_playsets',
      'update_playset',
      'save_load_order',
    ])
  })
})
