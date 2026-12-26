<script setup>
import { computed, nextTick, ref, watch } from 'vue'
import { localizedPlaysetName, t } from '../languages'

const props = defineProps({
  open: { type: Boolean, default: false },
  mods: { type: Array, default: () => [] },
  playsets: { type: Array, default: () => [] },
  currentPlaysetId: { type: String, default: '' },
  currentActiveIds: { type: Array, default: () => [] },
  busy: { type: Boolean, default: false },
  error: { type: String, default: '' },
})

const emit = defineEmits(['close', 'submit'])

const selectedIds = ref([])
const filterText = ref('')
const filterInput = ref(null)

const modIdentitySets = computed(() => (
  (props.mods || []).map(mod => new Set(
    [mod?.id, ...(Array.isArray(mod?.alternate_ids) ? mod.alternate_ids : [])]
      .map(id => String(id || '').trim())
      .filter(Boolean),
  ))
))

const singleModName = computed(() => {
  const first = props.mods?.[0]
  return first?.effective_name || first?.display_name || first?.pack_name || ''
})

const playsetRows = computed(() => {
  const totalMods = modIdentitySets.value.length
  const activeSet = new Set((props.currentActiveIds || []).map(id => String(id || '').trim()).filter(Boolean))
  return (props.playsets || []).map(playset => {
    const isCurrent = playset.id === props.currentPlaysetId
    const storedIds = Array.isArray(playset.mod_ids) ? playset.mod_ids : []
    const memberSet = isCurrent
      ? activeSet
      : new Set(storedIds.map(id => String(id || '').trim()).filter(Boolean))
    const existingCount = modIdentitySets.value.filter(idSet => (
      [...idSet].some(id => memberSet.has(id))
    )).length
    const addingCount = Math.max(0, totalMods - existingCount)
    const allIncluded = totalMods > 0 && addingCount === 0
    return {
      id: playset.id,
      displayName: localizedPlaysetName(playset),
      isCurrent,
      modCount: isCurrent ? activeSet.size : storedIds.length,
      existingCount,
      addingCount,
      allIncluded,
      partiallyIncluded: existingCount > 0 && addingCount > 0,
    }
  })
})

const filteredRows = computed(() => {
  const needle = filterText.value.trim().toLocaleLowerCase()
  if (!needle) return playsetRows.value
  return playsetRows.value.filter(row => row.displayName.toLocaleLowerCase().includes(needle))
})

const availableRows = computed(() => playsetRows.value.filter(row => !row.allIncluded))
const visibleAvailableRows = computed(() => filteredRows.value.filter(row => !row.allIncluded))
const selectedSet = computed(() => new Set(selectedIds.value))

const allVisibleSelected = computed(() => (
  visibleAvailableRows.value.length > 0
  && visibleAvailableRows.value.every(row => selectedSet.value.has(row.id))
))

const showFilter = computed(() => props.playsets.length >= 6)

const close = () => {
  if (!props.busy) emit('close')
}

const togglePlayset = row => {
  if (props.busy || row.allIncluded) return
  if (selectedSet.value.has(row.id)) {
    selectedIds.value = selectedIds.value.filter(id => id !== row.id)
  } else {
    selectedIds.value = [...selectedIds.value, row.id]
  }
}

const toggleSelectAll = () => {
  if (props.busy || !visibleAvailableRows.value.length) return
  const visibleIds = new Set(visibleAvailableRows.value.map(row => row.id))
  if (allVisibleSelected.value) {
    selectedIds.value = selectedIds.value.filter(id => !visibleIds.has(id))
  } else {
    selectedIds.value = [...new Set([...selectedIds.value, ...visibleIds])]
  }
}

const submit = () => {
  if (props.busy || !selectedIds.value.length || !props.mods.length) return
  emit('submit', [...selectedIds.value])
}

const onKeydown = event => {
  if (event.key === 'Escape') {
    event.preventDefault()
    event.stopPropagation()
    close()
  }
}

watch(() => props.open, async open => {
  if (!open) return
  selectedIds.value = []
  filterText.value = ''
  await nextTick()
  if (showFilter.value) filterInput.value?.focus()
}, { immediate: true })
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="modal-backdrop" data-testid="add-to-playsets-modal" @mousedown.self="close">
      <form
        class="modal-card add-playsets-modal"
        role="dialog"
        aria-modal="true"
        :aria-label="t('playsetBatch.title')"
        @submit.prevent="submit"
        @keydown="onKeydown"
      >
        <header class="modal-header">
          <div>
            <span class="eyebrow">{{ t('playsetBatch.eyebrow') }}</span>
            <h2>{{ t('playsetBatch.title') }}</h2>
          </div>
          <button
            type="button"
            class="icon-button"
            :disabled="busy"
            :aria-label="t('common.close')"
            @click="close"
          >×</button>
        </header>

        <div class="modal-body add-playsets-body">
          <p class="add-playsets-summary">
            {{ mods.length === 1
              ? t('playsetBatch.singleModSummary', { name: singleModName })
              : t('playsetBatch.multiModSummary', { count: mods.length }) }}
          </p>

          <div v-if="mods.length > 1" class="add-playsets-mods-preview" data-testid="add-playsets-mods-preview">
            <span
              v-for="mod in mods"
              :key="mod.id"
              class="add-playsets-mod-chip"
              :title="mod.pack_name || mod.effective_name"
            >{{ mod.effective_name || mod.display_name || mod.pack_name }}</span>
          </div>

          <div class="add-playsets-toolbar">
            <input
              v-if="showFilter"
              ref="filterInput"
              v-model="filterText"
              type="text"
              class="add-playsets-filter"
              autocomplete="off"
              :disabled="busy"
              :placeholder="t('playsetBatch.filterPlaceholder')"
              data-testid="add-playsets-filter"
            />
            <span class="add-playsets-counter" data-testid="add-playsets-counter">
              {{ t('playsetBatch.selectedCount', { selected: selectedIds.length, available: availableRows.length }) }}
            </span>
            <button
              type="button"
              class="secondary-button add-playsets-select-all"
              :disabled="busy || !visibleAvailableRows.length"
              data-testid="add-playsets-toggle-all"
              @click="toggleSelectAll"
            >
              {{ allVisibleSelected ? t('playsetBatch.clearSelection') : t('playsetBatch.selectAll') }}
            </button>
          </div>

          <div v-if="!availableRows.length && playsetRows.length" class="add-playsets-notice" data-testid="add-playsets-all-included">
            {{ t('playsetBatch.allAlreadyContained') }}
          </div>

          <div class="add-playsets-list" role="group" :aria-label="t('playsetBatch.title')">
            <div v-if="!filteredRows.length" class="add-playsets-empty">
              {{ t('playsetBatch.noMatchingPlaysets') }}
            </div>
            <label
              v-for="row in filteredRows"
              :key="row.id"
              class="add-playsets-row"
              :class="{
                selected: selectedSet.has(row.id),
                disabled: row.allIncluded || busy,
              }"
              :data-testid="`playset-option-${row.id}`"
            >
              <input
                type="checkbox"
                :checked="selectedSet.has(row.id)"
                :disabled="row.allIncluded || busy"
                @change="togglePlayset(row)"
              />
              <span class="add-playsets-row-main">
                <span class="add-playsets-row-name" :title="row.displayName">{{ row.displayName }}</span>
                <span v-if="row.isCurrent" class="add-playsets-badge current">{{ t('playsetBatch.currentBadge') }}</span>
              </span>
              <span class="add-playsets-row-meta">
                <span class="add-playsets-count">{{ t('playsetBatch.modCount', { count: row.modCount }) }}</span>
                <span v-if="row.allIncluded" class="add-playsets-status included">
                  {{ t('playsetBatch.alreadyContained') }}
                </span>
                <span v-else-if="row.partiallyIncluded" class="add-playsets-status partial">
                  {{ t('playsetBatch.partiallyContained', { existing: row.existingCount, total: mods.length, adding: row.addingCount }) }}
                </span>
                <span v-else class="add-playsets-status available">
                  {{ t('playsetBatch.willAddCount', { adding: row.addingCount }) }}
                </span>
              </span>
            </label>
          </div>

          <p v-if="error" class="folder-name-error" role="alert">{{ error }}</p>
        </div>

        <footer class="modal-footer">
          <button type="button" class="secondary-button" :disabled="busy" @click="close">
            {{ t('common.cancel') }}
          </button>
          <button
            type="submit"
            class="primary-button"
            :disabled="busy || !selectedIds.length || !mods.length"
            data-testid="add-playsets-submit"
          >
            {{ selectedIds.length
              ? t('playsetBatch.confirmAction', { count: selectedIds.length })
              : t('playsetBatch.confirmEmpty') }}
          </button>
        </footer>
      </form>
    </div>
  </Teleport>
</template>
