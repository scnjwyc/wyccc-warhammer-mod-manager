// @vitest-environment jsdom

import { mount } from '@vue/test-utils'
import { afterEach, describe, expect, it } from 'vitest'

import AddToPlaysetsModal from '../AddToPlaysetsModal.vue'
import { applyInterfaceLanguage } from '../../languages'

const sampleMods = [
  { id: 'mod-a', pack_name: 'a.pack', effective_name: 'Alpha Mod', alternate_ids: ['legacy:a.pack'] },
  { id: 'mod-b', pack_name: 'b.pack', effective_name: 'Beta Mod' },
]

const samplePlaysets = [
  { id: 'default', name: '默认', is_default: true, mod_ids: ['mod-a', 'mod-b'] },
  { id: 'campaign', name: '战役档', is_default: false, mod_ids: ['legacy:a.pack'] },
  { id: 'coop', name: '联机档', is_default: false, mod_ids: ['mod-x'] },
]

describe('AddToPlaysetsModal', () => {
  afterEach(() => {
    applyInterfaceLanguage('zh-CN')
    document.body.innerHTML = ''
  })

  it('shows containment statuses, disables fully contained playsets, and submits checked targets', async () => {
    const wrapper = mount(AddToPlaysetsModal, {
      attachTo: document.body,
      props: {
        open: true,
        mods: sampleMods,
        playsets: samplePlaysets,
        currentPlaysetId: 'default',
        currentActiveIds: ['mod-a', 'mod-b'],
      },
    })

    const modal = document.body.querySelector('[data-testid="add-to-playsets-modal"]')
    expect(modal).not.toBeNull()
    expect(modal.textContent).toContain('已选择 2 个 MOD')
    expect(modal.querySelector('[data-testid="add-playsets-mods-preview"]').textContent).toContain('Alpha Mod')
    expect(modal.querySelector('[data-testid="add-playsets-mods-preview"]').textContent).toContain('Beta Mod')

    const defaultRow = modal.querySelector('[data-testid="playset-option-default"]')
    const campaignRow = modal.querySelector('[data-testid="playset-option-campaign"]')
    const coopRow = modal.querySelector('[data-testid="playset-option-coop"]')

    // Current playset already has both mods
    expect(defaultRow.textContent).toContain('当前')
    expect(defaultRow.textContent).toContain('已包含')
    expect(defaultRow.querySelector('input').disabled).toBe(true)

    // Campaign playset has legacy:a.pack (alternate_id of mod-a) => 1/2 included, +1 new
    expect(campaignRow.textContent).toContain('已含 1/2，将新增 1 项')
    expect(campaignRow.querySelector('input').disabled).toBe(false)

    // Coop playset has neither => +2 new
    expect(coopRow.textContent).toContain('将新增 2 项')
    expect(coopRow.querySelector('input').disabled).toBe(false)

    const submitButton = modal.querySelector('[data-testid="add-playsets-submit"]')
    expect(submitButton.disabled).toBe(true)

    // Toggle select all -> selects campaign and coop (skips default)
    await modal.querySelector('[data-testid="add-playsets-toggle-all"]').click()
    await wrapper.vm.$nextTick()
    expect(campaignRow.querySelector('input').checked).toBe(true)
    expect(coopRow.querySelector('input').checked).toBe(true)
    expect(defaultRow.querySelector('input').checked).toBe(false)
    expect(submitButton.disabled).toBe(false)
    expect(submitButton.textContent).toContain('添加到 2 个播放集')

    // Submit form
    modal.querySelector('form').dispatchEvent(new Event('submit', { cancelable: true }))
    await wrapper.vm.$nextTick()
    expect(wrapper.emitted('submit')).toEqual([[['campaign', 'coop']]])

    wrapper.unmount()
  })

  it('uses live currentActiveIds for the current playset and notices when all playsets already contain the MOD', async () => {
    const wrapper = mount(AddToPlaysetsModal, {
      attachTo: document.body,
      props: {
        open: true,
        mods: [sampleMods[0]],
        playsets: [
          { id: 'default', name: '默认', is_default: true, mod_ids: [] },
          { id: 'campaign', name: '战役档', is_default: false, mod_ids: ['mod-a'] },
        ],
        currentPlaysetId: 'default',
        currentActiveIds: ['mod-a'],
      },
    })

    const modal = document.body.querySelector('[data-testid="add-to-playsets-modal"]')
    expect(modal.querySelector('[data-testid="add-playsets-all-included"]')).not.toBeNull()
    expect(modal.querySelector('[data-testid="add-playsets-submit"]').disabled).toBe(true)
    expect(modal.querySelector('[data-testid="add-playsets-toggle-all"]').disabled).toBe(true)

    wrapper.unmount()
  })

  it('filters playsets when there are 6 or more and toggles selection for visible items only', async () => {
    const manyPlaysets = [
      { id: 'default', name: '默认', is_default: true, mod_ids: [] },
      { id: 'p1', name: '帝国战役', is_default: false, mod_ids: [] },
      { id: 'p2', name: '震旦战役', is_default: false, mod_ids: [] },
      { id: 'p3', name: '混沌联机', is_default: false, mod_ids: [] },
      { id: 'p4', name: '精简测试', is_default: false, mod_ids: [] },
      { id: 'p5', name: '高精战役', is_default: false, mod_ids: [] },
    ]
    const wrapper = mount(AddToPlaysetsModal, {
      attachTo: document.body,
      props: {
        open: true,
        mods: [sampleMods[0]],
        playsets: manyPlaysets,
        currentPlaysetId: 'default',
        currentActiveIds: [],
      },
    })

    const modal = document.body.querySelector('[data-testid="add-to-playsets-modal"]')
    const filterInput = modal.querySelector('[data-testid="add-playsets-filter"]')
    expect(filterInput).not.toBeNull()

    filterInput.value = '战役'
    filterInput.dispatchEvent(new Event('input'))
    await wrapper.vm.$nextTick()

    expect(modal.querySelectorAll('.add-playsets-row')).toHaveLength(3)
    await modal.querySelector('[data-testid="add-playsets-toggle-all"]').click()
    await wrapper.vm.$nextTick()

    modal.querySelector('form').dispatchEvent(new Event('submit', { cancelable: true }))
    await wrapper.vm.$nextTick()
    expect(wrapper.emitted('submit')).toEqual([[['p1', 'p2', 'p5']]])

    wrapper.unmount()
  })
})
