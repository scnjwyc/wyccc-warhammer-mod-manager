// @vitest-environment jsdom

import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { invokeMock } = vi.hoisted(() => ({ invokeMock: vi.fn() }))
vi.mock('../bridge', () => ({ invoke: invokeMock }))

import App from '../App.vue'
import { useAppStore } from '../store'

describe('batch add mods to multiple playsets via context menu', () => {
  let wrapper
  let store
  let pinia

  beforeEach(() => {
    pinia = createPinia()
    setActivePinia(pinia)
    store = useAppStore()
    store.settings = { selected_game: 'warhammer3' }
    store.pathHealth = { game_ready: true }
    store.mods = [
      { id: 'mod-a', pack_name: 'a.pack', effective_name: 'Mod A', source: 'data', pack_type: 'mod' },
      { id: 'mod-b', pack_name: 'b.pack', effective_name: 'Mod B', source: 'data', pack_type: 'mod' },
      { id: 'mod-c', pack_name: 'c.pack', effective_name: 'Mod C', source: 'data', pack_type: 'mod' },
    ]
    store.activeIds = ['mod-a']
    store.currentPlaysetId = 'default'
    store.playsets = [
      { id: 'default', name: '默认', is_default: true, mod_ids: ['mod-a'] },
      { id: 'campaign', name: '战役', is_default: false, mod_ids: [] },
      { id: 'coop', name: '联机', is_default: false, mod_ids: ['mod-b'] },
    ]
    vi.spyOn(store, 'bootstrap').mockResolvedValue({})
    invokeMock.mockReset()
    invokeMock.mockImplementation(async (method, ...args) => {
      if (method === 'add_mods_to_playsets') {
        const [modIds, playsetIds, gameId] = args
        const updatedPlaysets = store.playsets.map(playset => {
          if (!playsetIds.includes(playset.id)) return playset
          return {
            ...playset,
            mod_ids: [...new Set([...playset.mod_ids, ...modIds])],
          }
        })
        const current = updatedPlaysets.find(item => item.id === store.currentPlaysetId)
        return {
          game_id: gameId,
          playsets: updatedPlaysets,
          current_playset: current,
          ordered_mod_ids: current.mod_ids,
          missing_mod_ids: [],
          mod_count: modIds.length,
          updated_playset_ids: playsetIds,
          unchanged_playset_ids: [],
          added_entries_count: modIds.length * playsetIds.length,
          current_playset_changed: playsetIds.includes(store.currentPlaysetId),
        }
      }
      if (method === 'update_playset') {
        const [playsetId, modIds] = args
        return {
          playsets: store.playsets.map(p => (p.id === playsetId ? { ...p, mod_ids: modIds } : p)),
          current_playset: { ...store.currentPlayset, mod_ids: modIds },
        }
      }
      if (method === 'save_load_order') return { order_token: 'saved-token', backup: null }
      if (method === 'get_mod_preview') return { url: '' }
      if (method === 'get_diagnostics_history') return []
      return {}
    })
  })

  afterEach(async () => {
    wrapper?.unmount()
    wrapper = null
    document.body.innerHTML = ''
    await store.flushPlaysetUpdates()
    vi.restoreAllMocks()
  })

  it('adds multiple selected MODs to multiple playsets from the context menu', async () => {
    wrapper = mount(App, {
      attachTo: document.body,
      global: { plugins: [pinia] },
    })
    await flushPromises()
    invokeMock.mockClear()

    // Multi-select mod-b and mod-c in inactive panel
    store.selectedIds = ['mod-b', 'mod-c']
    store.selectedId = 'mod-b'
    await flushPromises()

    // Right-click mod-b in inactive list
    const inactivePanel = wrapper.get('.list-panel:not(.active-panel)')
    const firstRow = inactivePanel.findAll('.mod-row')[0]
    await firstRow.trigger('contextmenu', { clientX: 120, clientY: 160 })
    await flushPromises()

    const addMenuButton = wrapper.get('[data-testid="context-add-to-playsets"]')
    expect(addMenuButton.text()).toContain('添加到播放集（2项）')
    await addMenuButton.trigger('click')
    await flushPromises()

    const modal = document.body.querySelector('[data-testid="add-to-playsets-modal"]')
    expect(modal).not.toBeNull()

    // Check campaign and coop playsets
    await modal.querySelector('[data-testid="playset-option-campaign"] input').click()
    await modal.querySelector('[data-testid="playset-option-coop"] input').click()
    await flushPromises()

    modal.querySelector('form').dispatchEvent(new Event('submit', { cancelable: true }))
    await flushPromises()

    expect(invokeMock).toHaveBeenCalledWith(
      'add_mods_to_playsets',
      ['mod-b', 'mod-c'],
      ['campaign', 'coop'],
      'warhammer3',
    )
    expect(document.body.querySelector('[data-testid="add-to-playsets-modal"]')).toBeNull()
    expect(store.playsets.find(p => p.id === 'campaign').mod_ids).toEqual(['mod-b', 'mod-c'])
    expect(store.playsets.find(p => p.id === 'coop').mod_ids).toEqual(['mod-b', 'mod-c'])
    // Current playset wasn't chosen, so activeIds remains untouched
    expect(store.activeIds).toEqual(['mod-a'])
  })
})
