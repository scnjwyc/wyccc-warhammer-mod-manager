import { describe, expect, it } from 'vitest'

import {
  getSearchSuggestions,
  insertByDefaultLoadOrder,
  matchesSearchTokens,
  parseSearchToken,
  sortDisplayedMods,
} from '../modSearch'
import { applyInterfaceLanguage } from '../languages'

const typeMap = {
  language: '语言包',
  ui: 'UI',
  unknown: '未知',
}

const mods = [
  {
    id: 'a',
    effective_name: '震旦兵种扩展',
    pack_name: 'cth_units.pack',
    author: 'Wyccc',
    source: 'data',
    mod_types: ['language', 'ui'],
    updated_at: 200,
    created_at: 100,
    subscribed_at: 300,
  },
  {
    id: 'b',
    effective_name: 'Empire Overhaul',
    pack_name: 'empire.pack',
    author: 'Other Author',
    source: 'workshop',
    mod_types: ['unknown'],
    updated_at: 100,
    created_at: 300,
    subscribed_at: 100,
  },
]

describe('RimCrow-style multi-condition MOD search', () => {
  it('parses fields, Chinese aliases, plain text and exclusions', () => {
    expect(parseSearchToken('类型:语言包')).toMatchObject({
      type: 'rule',
      key: 'type',
      value: '语言包',
      exclude: false,
    })
    expect(parseSearchToken('-author:Other')).toMatchObject({
      type: 'rule',
      key: 'author',
      value: 'Other',
      exclude: true,
    })
    expect(parseSearchToken('震旦')).toMatchObject({ type: 'text', value: '震旦' })
    expect(parseSearchToken('type:')).toBeNull()
  })

  it('parses and suggests Spanish search syntax', () => {
    applyInterfaceLanguage('es-ES')

    expect(parseSearchToken('nombre:Empire')).toMatchObject({
      type: 'rule',
      key: 'name',
      value: 'Empire',
    })
    expect(getSearchSuggestions('')[0].value).toBe('nombre:')

    applyInterfaceLanguage('zh-CN')
  })

  it('supports multiple type-aware conditions with AND, OR and exclusion', () => {
    const typeToken = parseSearchToken('type:语言包')
    const authorToken = parseSearchToken('author:Wyccc')
    const excludedSource = parseSearchToken('-source:workshop')

    expect(matchesSearchTokens(mods[0], [typeToken, authorToken, excludedSource], 'AND', typeMap)).toBe(true)
    expect(matchesSearchTokens(mods[1], [typeToken, authorToken], 'AND', typeMap)).toBe(false)
    expect(matchesSearchTokens(mods[1], [typeToken, parseSearchToken('name:Empire')], 'OR', typeMap)).toBe(true)
  })
})

describe('display-only sorting', () => {
  it('sorts by the persisted primary MOD type order', () => {
    const original = [
      { id: 'ui', pack_name: 'a.pack', mod_types: ['ui'] },
      { id: 'unknown', pack_name: 'z.pack', mod_types: ['unknown'] },
      { id: 'overhaul', pack_name: 'c.pack', mod_types: ['overhaul'] },
      { id: 'multi', pack_name: 'b.pack', mod_types: ['ui', 'overhaul'] },
    ]
    const ranks = { overhaul: 0, ui: 1, unknown: 2 }

    expect(sortDisplayedMods(original, 'type', false, ranks).map(mod => mod.id)).toEqual([
      'overhaul', 'ui', 'multi', 'unknown',
    ])
    expect(sortDisplayedMods(original, 'type', true, ranks).map(mod => mod.id)).toEqual([
      'unknown', 'multi', 'ui', 'overhaul',
    ])
  })

  it('sorts a copied list and keeps priority order unchanged', () => {
    const original = [mods[1], mods[0]]
    const byFile = sortDisplayedMods(original, 'filename', false)
    const byUpdated = sortDisplayedMods(original, 'updated', true)

    expect(byFile.map(mod => mod.id)).toEqual(['a', 'b'])
    expect(byUpdated.map(mod => mod.id)).toEqual(['a', 'b'])
    expect(sortDisplayedMods(original, 'priority', false)).toEqual(original)
    expect(original.map(mod => mod.id)).toEqual(['b', 'a'])
    expect(byFile).not.toBe(original)
  })

  it('sorts Workshop MODs by the Steam subscription time', () => {
    expect(sortDisplayedMods(mods, 'subscription', true).map(mod => mod.id)).toEqual(['a', 'b'])
    expect(sortDisplayedMods(mods, 'subscription', false).map(mod => mod.id)).toEqual(['b', 'a'])
  })
})

describe('default load-order placement', () => {
  it('inserts a newly enabled MOD by case-insensitive Pack filename', () => {
    const modsById = new Map([
      ['units', { id: 'units', pack_name: 'cth_units.pack' }],
      ['zeta', { id: 'zeta', pack_name: 'zeta.pack' }],
      ['patch', { id: 'patch', pack_name: '!compat_patch.pack' }],
      ['middle', { id: 'middle', pack_name: 'miao.pack' }],
    ])

    expect(insertByDefaultLoadOrder(['units', 'zeta'], 'patch', modsById)).toEqual([
      'patch', 'units', 'zeta',
    ])
    expect(insertByDefaultLoadOrder(['units', 'zeta'], 'middle', modsById)).toEqual([
      'units', 'middle', 'zeta',
    ])
  })

  it('does not let a manually top-moved late-alphabet MOD pull subsequent MODs to position 1', () => {
    const modsById = new Map([
      ['unique', { id: 'unique', pack_name: '!!!!!!!!!!!!!!!!!Unique_Faction_UI_III.pack' }],
      ['landmark', { id: 'landmark', pack_name: '!!!!!!!!!!landmark_comp_cn.pack' }],
      ['settlement', { id: 'settlement', pack_name: '!!!!!!!!!Settlement_Capture_Pics.pack' }],
      ['combine', { id: 'combine', pack_name: '!!!!!!!COMBINE_ALL_CN.pack' }],
      ['ttcn', { id: 'ttcn', pack_name: 'TTCN-ZAXIANG.pack' }],
      ['tbf', { id: 'tbf', pack_name: 'tbf_shared_defeat_traits.pack' }],
      ['wyccc', { id: 'wyccc', pack_name: 'wyccc_mod_manager.pack' }],
      ['alpha', { id: 'alpha', pack_name: 'alpha_units.pack' }],
      ['midBang', { id: 'midBang', pack_name: '!!!!!!!!!!!!super_patch.pack' }],
      ['ultraBang', { id: 'ultraBang', pack_name: '!!!!!!!!!!!!!!!!!!!!ultra_top.pack' }],
    ])

    let order = ['ttcn', 'unique', 'landmark', 'settlement', 'combine']
    order = insertByDefaultLoadOrder(order, 'tbf', modsById)
    expect(order).toEqual(['ttcn', 'unique', 'landmark', 'settlement', 'combine', 'tbf'])

    order = insertByDefaultLoadOrder(order, 'wyccc', modsById)
    expect(order).toEqual(['ttcn', 'unique', 'landmark', 'settlement', 'combine', 'tbf', 'wyccc'])

    order = insertByDefaultLoadOrder(order, 'alpha', modsById)
    expect(order).toEqual(['ttcn', 'unique', 'landmark', 'settlement', 'combine', 'alpha', 'tbf', 'wyccc'])

    order = insertByDefaultLoadOrder(order, 'midBang', modsById)
    expect(order).toEqual(['ttcn', 'unique', 'midBang', 'landmark', 'settlement', 'combine', 'alpha', 'tbf', 'wyccc'])

    order = insertByDefaultLoadOrder(order, 'ultraBang', modsById)
    expect(order).toEqual(['ttcn', 'ultraBang', 'unique', 'midBang', 'landmark', 'settlement', 'combine', 'alpha', 'tbf', 'wyccc'])
  })

  it('preserves manual positions for top-moved, bottom-moved, and locally relocated MODs', () => {
    const modsById = new Map([
      ['bang', { id: 'bang', pack_name: '!bottom_override.pack' }],
      ['alpha', { id: 'alpha', pack_name: 'alpha.pack' }],
      ['beta', { id: 'beta', pack_name: 'beta.pack' }],
      ['charlie', { id: 'charlie', pack_name: 'charlie.pack' }],
      ['delta', { id: 'delta', pack_name: 'delta.pack' }],
      ['middle', { id: 'middle', pack_name: 'middle.pack' }],
      ['omega', { id: 'omega', pack_name: 'omega.pack' }],
      ['zeta', { id: 'zeta', pack_name: 'zeta.pack' }],
    ])

    // 2-item tie with zeta moved above alpha keeps zeta at top and appends middle after alpha
    expect(insertByDefaultLoadOrder(['zeta', 'alpha'], 'middle', modsById)).toEqual([
      'zeta', 'alpha', 'middle',
    ])

    // Early-alphabet MOD manually moved to the bottom stays at the bottom
    expect(insertByDefaultLoadOrder(['alpha', 'beta', 'delta', 'bang'], 'middle', modsById)).toEqual([
      'alpha', 'beta', 'delta', 'middle', 'bang',
    ])

    // Submod moved directly above its parent stays attached above that parent
    expect(insertByDefaultLoadOrder(['alpha', 'zeta', 'delta', 'omega'], 'beta', modsById)).toEqual([
      'alpha', 'beta', 'zeta', 'delta', 'omega',
    ])

    // MOD moved directly below another MOD stays attached below it
    expect(insertByDefaultLoadOrder(['alpha', 'beta', 'bang', 'delta', 'omega'], 'charlie', modsById)).toEqual([
      'alpha', 'beta', 'bang', 'charlie', 'delta', 'omega',
    ])
  })
})
