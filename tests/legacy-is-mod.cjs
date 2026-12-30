// fossic-mod-index-ui/src/data.ts v1 guards, with TypeScript annotations removed.
function isRecord(value) {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}
function isStrings(value) {
  return Array.isArray(value) && value.every(item => typeof item === 'string')
}
function isLabels(value) {
  return isRecord(value) && Object.values(value).every(item => typeof item === 'string')
}
function isMod(value) {
  if (!isRecord(value)) return false
  return ['mod_id', 'mod_name_cn', 'mod_version', 'mod_category', 'mod_language'].every(key => typeof value[key] === 'string')
    && isStrings(value.mod_game_versions) && isStrings(value.mod_author_names)
    && (value.mod_translator_names === undefined || isStrings(value.mod_translator_names))
    && (value.mod_name_en === undefined || typeof value.mod_name_en === 'string')
    && (value.mod_update_date === null || (typeof value.mod_update_date === 'number' && Number.isFinite(value.mod_update_date)))
    && isRecord(value.thread_meta) && Number.isSafeInteger(value.thread_meta.tid) && Number(value.thread_meta.tid) > 0
    && (value.mod_releases == null || (Array.isArray(value.mod_releases) && value.mod_releases.every(release => isRecord(release)
      && Number.isSafeInteger(release.attachment_id) && Number(release.attachment_id) > 0 && typeof release.game_version === 'string'
      && (release.download_count === null || (Number.isSafeInteger(release.download_count) && Number(release.download_count) >= 0)))))
    && (value.admin_notes === undefined || (isRecord(value.admin_notes) && (value.admin_notes.mod_index_comment == null || typeof value.admin_notes.mod_index_comment === 'string')))
}
const mods = JSON.parse(require('node:fs').readFileSync(0, 'utf8'))
if (!Array.isArray(mods) || !mods.every(isMod)) process.exitCode = 1
