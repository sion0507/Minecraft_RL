// Shipping stair macro over installed physics and a scripted server; never Minecraft evidence.
const assert = require('node:assert/strict')
const vm = require('node:vm')
const loadBridge = require('./bridge_harness.cjs')
const { Physics, PlayerState } = require('../bridge/node_modules/prismarine-physics')
const { Vec3 } = require('../bridge/node_modules/vec3')
const data = require('../bridge/node_modules/minecraft-data')('1.16.5')
const Block = require('../bridge/node_modules/prismarine-block')('1.16.5')

const plain = value => JSON.parse(JSON.stringify(value))

// Standing on y=64 at (0,65,0); everything east of x=1 is rock up to y=70.
function scene ({ blocks = {}, stock = {}, tool = 'iron_pickaxe', durability = 250, digTicks = 3, position = [0.5, 65, 0.5],
  onGround = true, onDig = null } = {}) {
  const changed = new Map(Object.entries(blocks))
  const name = ({ x, y, z }) => changed.get([x, y, z].join(',')) ?? (y < 65 || (x >= 1 && y <= 70) ? 'stone' : 'air')
  const world = { getBlock (point) {
    const cell = point.floored()
    const block = new Block(data.blocksByName[name(cell)].id, 0, 0)
    block.position = cell
    return block
  } }
  const reads = new Set()
  const control = { forward: false, back: false, left: false, right: false, jump: false, sprint: false, sneak: false }
  const dug = []
  const bot = {
    entity: { position: new Vec3(...position), velocity: new Vec3(0, -0.0784, 0), onGround, yaw: -Math.PI / 2, pitch: 0,
      effects: {}, eyeHeight: 1.62, metadata: { 0: 0, 1: 300 } },
    jumpTicks: 0, jumpQueued: false, fireworkRocketDuration: 0, version: '1.16.5', health: 20, entities: {}, physicsEnabled: false,
    heldItem: tool ? { name: tool, maxDurability: 250, durabilityUsed: 250 - durability } : null,
    inventory: { slots: [], items: () => [...Object.entries(stock).filter(([, count]) => count > 0).map(([name, count]) => ({ name, count })),
      ...(bot.heldItem && !Object.hasOwn(stock, bot.heldItem.name) ? [{ ...bot.heldItem, count: 1 }] : [])] },
    async equip (item) { bot.heldItem = item },
    async placeBlock (reference, face) {
      const point = reference.position.plus(face)
      const item = bot.heldItem.name
      if (world.getBlock(point).name !== 'air' || stock[item] < 1) throw Error('invalid placement')
      changed.set(point.toArray().join(','), item)
      stock[item]--
    },
    blockAt (point) { reads.add(point.toArray().join(',')); return world.getBlock(point) },
    digTime: () => digTicks * 50, swingArm () {},
    setControlState (key, value) { control[key] = value },
    clearControlStates () { for (const key of Object.keys(control)) control[key] = false },
    async lookAt (point) { const delta = point.minus(this.entity.position); this.entity.yaw = Math.atan2(-delta.x, -delta.z) },
    _client: { write (packet, { status, location }) {
      if (status !== 2) return
      changed.set(location.toArray().join(','), 'air')
      dug.push(location.toArray())
      if (onDig) onDig(location.toArray(), changed)
      if (bot.heldItem && ++bot.heldItem.durabilityUsed >= 250) bot.heldItem = null
    } }
  }
  const physics = Physics(data, world)
  const c = loadBridge({ fixtureBot: bot })
  vm.runInContext(`bot = fixtureBot; episode = { episode_id: 'stair', attempt_id: 'fixture' }
    frozen = connected = pauseVerified = true; pause = async () => {}`, c)
  c.advance = async () => {
    if (bot.health > 0) physics.simulatePlayer(new PlayerState(bot, control), world).apply(bot)
    bot.clearControlStates()
    vm.runInContext('activeTicks++', c)
    if (c.afterTick) c.afterTick(bot)
    return 1
  }
  const observe = async () => plain(await c.dispatch({ request_id: 'observe', method: 'observe', payload: {} }, false))
  const stair = async (params = {}, maxTicks = 400) => {
    const state = await observe()
    const candidate = { candidate_id: 'stair', action_kind: 'stair_down', max_ticks: maxTicks, stop_rule_id: 'stair',
      source_obs_id: state.obs_id, description: 'stair',
      params: { direction: [1, 0], stairs: 1, stop_blocks: ['diamond_ore'], map_version: state.map_version, ...params } }
    return plain(await c.dispatch({ request_id: 'step', method: 'step', payload: { candidate } }, false))
  }
  const wait = async () => {
    const state = await observe()
    return plain(await c.dispatch({ request_id: 'wait', method: 'step', payload: { candidate: { candidate_id: 'hold',
      action_kind: 'wait', params: {}, max_ticks: 20, stop_rule_id: 'hold', source_obs_id: state.obs_id, description: 'hold' } } }, false))
  }
  const tunnel = async (params = {}, maxTicks = 400) => {
    const state = await observe()
    const candidate = { candidate_id: 'tunnel', action_kind: 'tunnel', max_ticks: maxTicks, stop_rule_id: 'tunnel',
      source_obs_id: state.obs_id, description: 'tunnel',
      params: { direction: [1, 0], cells: 1, height: 2, stop_blocks: ['diamond_ore'], map_version: state.map_version, ...params } }
    return plain(await c.dispatch({ request_id: 'step', method: 'step', payload: { candidate } }, false))
  }
  return { c, bot, dug, reads, changed, observe, stair, wait, tunnel }
}

const kinds = (step, kind) => step.events.filter(event => event.kind === kind)

async function main () {
  {
    const s = scene()
    const step = await s.stair({ stairs: 4 })
    assert.equal(step.reason, 'stairs_completed')
    assert.equal(step.invalid, false)
    assert.equal(step.stable_boundary, true)
    assert.ok(step.actual_ticks >= 1 && step.actual_ticks <= 400, 'tick accounting')
    assert.deepEqual(step.observation.position.map(Math.floor).slice(0, 2), [4, 61], 'four stairs east and down')
    assert.equal(step.observation.position[1], 61, 'stands on an observed floor')
    assert.equal(kinds(step, 'descended').length, 4)
    assert.equal(kinds(step, 'mined').length, 12)
    assert.deepEqual(s.dug.slice(0, 6), [[1, 66, 0], [1, 65, 0], [1, 64, 0], [2, 65, 0], [2, 64, 0], [2, 63, 0]], 'top-down so each cut exposes the next cell')
    assert.deepEqual(step.path, [[1.5, 64, 0.5], [2.5, 63, 0.5], [3.5, 62, 0.5], [4.5, 61, 0.5]])
    assert.ok(step.distance_moved > 4)
    assert.equal(step.observation.health, 20)
    assert.equal(step.observation.hidden_hazard_peek, false)
  }
  {
    const baseline = await scene().stair({ stairs: 2 })
    for (const hidden of ['diamond_ore', 'lava', 'water']) {
      const s = scene({ blocks: { '4,64,3': hidden } })
      const step = await s.stair({ stairs: 2 })
      assert.equal(step.reason, 'stairs_completed', hidden)
      assert.equal(step.actual_ticks, baseline.actual_ticks, hidden)
      assert.deepEqual(step.observation.position, baseline.observation.position, hidden)
      assert.equal(s.reads.has('4,64,3'), false, 'hidden cell never read')
    }
  }
  {
    const s = scene({ blocks: { '3,63,0': 'diamond_ore' } })
    const step = await s.stair({ stairs: 4 })
    assert.equal(step.reason, 'ore_exposed')
    assert.equal(kinds(step, 'exposed')[0].item, 'diamond_ore')
    assert.deepEqual(kinds(step, 'exposed')[0].position, [3, 63, 0])
    assert.equal(step.stable_boundary, true)
    assert.equal(step.stop_evidence[1], 'ore_exposed')
    const next = await s.stair({ stairs: 1 })
    assert.equal(next.reason, 'stairs_completed', 'the same exposure must not stop again')
    assert.equal(kinds(next, 'exposed').length, 0)
    const blocked = await s.stair({ stairs: 1 })
    assert.equal(blocked.reason, 'ore_in_path', 'a stop ore is never cut by the descent')
    assert.equal(s.dug.some(point => point.join(',') === '3,63,0'), false)
  }
  {
    const s = scene({ blocks: { '3,63,0': 'coal_ore' } })
    const step = await s.stair({ stairs: 2 })
    assert.equal(step.reason, 'stairs_completed', 'other ore stays on the map only')
    assert.ok(step.observation.observed_map.some(cell => cell.block === 'coal_ore'))
    assert.equal(kinds(step, 'exposed').length, 0)
  }
  {
    const s = scene({ blocks: { '3,63,0': 'iron_ore' } })
    const step = await s.stair({ stairs: 2, stop_blocks: ['diamond_ore', 'iron_ore'] })
    assert.equal(step.reason, 'ore_exposed', 'goal ore stops')
    assert.equal(kinds(step, 'exposed')[0].item, 'iron_ore')
  }
  {
    const s = scene({ blocks: { '1,63,0': 'lava' } })
    const step = await s.stair({ stairs: 1 })
    assert.equal(step.reason, 'observed_hazard')
    assert.equal(step.observation.position[1], 65, 'never stepped onto the exposed lava')
    assert.equal(kinds(step, 'descended').length, 0)
    assert.equal(kinds(step, 'exposed')[0].item, 'lava')
    assert.equal(step.observation.health, 20)
  }
  {
    const s = scene({ blocks: { '1,65,1': 'lava' } })
    const step = await s.stair({ stairs: 1 })
    assert.equal(step.reason, 'observed_hazard', 'lava beside the corridor')
    assert.equal(kinds(step, 'mined').length < 3, true)
  }
  {
    const s = scene({ blocks: { '1,63,0': 'air', '1,62,0': 'air' } })
    const step = await s.stair({ stairs: 1 })
    assert.equal(step.reason, 'unsafe_floor')
    assert.equal(step.observation.position[1], 65)
    assert.equal(step.stable_boundary, true)
  }
  {
    const s = scene({ position: [0.32, 65, 0.5] })
    const step = await s.stair({ stairs: 1 })
    assert.equal(step.reason, 'stairs_completed', 'floor hidden by the ledge needs a nudge, not a blind step')
  }
  {
    const s = scene({ onGround: false })
    const step = await s.stair({ stairs: 1 })
    assert.equal(step.reason, 'stairs_completed', 'reset state has not yet observed the ground')
    assert.equal(kinds(step, 'mined').length, 3)
  }
  {
    const s = scene({ durability: 2 })
    const step = await s.stair({ stairs: 2 })
    assert.equal(step.reason, 'tool_broken')
    assert.equal(step.observation.tool, null)
    assert.equal(kinds(step, 'mined').length, 2)
    assert.equal(kinds(step, 'descended').length, 0)
  }
  {
    const s = scene()
    const step = await s.stair({ stairs: 4 }, 20)
    assert.equal(step.reason, 'macro_tick_limit')
    assert.equal(step.actual_ticks, 20)
    assert.equal(kinds(step, 'stopped').length, 1)
  }
  {
    const s = scene()
    vm.runInContext('activeTicks = budget - 10', s.c)
    const step = await s.stair({ stairs: 4 }, 10)
    assert.equal(step.reason, 'active_tick_limit')
    assert.equal(step.truncated, true)
    assert.equal(step.actual_ticks, 10)
  }
  for (const [label, options, params] of [
    ['too many stairs', {}, { stairs: 5 }], ['diagonal', {}, { direction: [1, 1] }], ['missing direction', {}, { direction: null }],
    ['diamond must stop', {}, { stop_blocks: ['iron_ore'] }], ['stop list is ores only', {}, { stop_blocks: ['diamond_ore', 'stone'] }],
    ['needs a pickaxe', { tool: null }, {}], ['axe is not a pickaxe', { tool: 'iron_axe' }, {}]
  ]) {
    const s = scene(options)
    const step = await s.stair(params)
    assert.equal(step.reason, 'invalid_stair', label)
    assert.equal(step.invalid, true, label)
    assert.equal(step.actual_ticks, 1, label)
    assert.deepEqual(s.dug, [], label)
  }
  {
    // Falling gravel refills the opened cell: only the new observation can reveal that.
    let refilled = false
    const s = scene({ onDig: (point, changed) => {
      if (point.join(',') === '1,65,0' && !refilled) { refilled = true; changed.set('1,66,0', 'gravel') }
    } })
    const step = await s.stair({ stairs: 1 })
    assert.equal(step.reason, 'stairs_completed')
    assert.equal(kinds(step, 'mined').length, 4)
  }
  {
    // A refill above the cell being cut hides it mid-dig (seen in actual Minecraft): start over from the top.
    let ticks = 0
    const s = scene({ digTicks: 6 })
    s.c.afterTick = () => { if (s.dug.length === 2 && ++ticks === 2) s.changed.set('1,65,0', 'gravel') }
    const step = await s.stair({ stairs: 1 })
    assert.equal(step.reason, 'unsafe_cut')
    assert.deepEqual(s.dug, [[1, 66, 0], [1, 65, 0]], 'new gravel above the active cut aborts that cut')
  }
  for (const [label, maxTicks, start] of [['macro cap', 10, null], ['active budget', 400, 'budget - 10']]) {
    // A refill seen on the cap's last tick ends the macro there; re-judging must not buy one more tick.
    let ticks = 0
    const s = scene({ digTicks: 6 })
    if (start) vm.runInContext(`activeTicks = ${start}`, s.c)
    s.c.afterTick = () => { if (++ticks === 10) s.changed.set('1,65,0', 'gravel') }
    const step = await s.stair({ stairs: 1 }, maxTicks)
    assert.equal(step.actual_ticks, 10, label)
    assert.equal(step.reason, start ? 'active_tick_limit' : 'macro_tick_limit', label)
    assert.equal(vm.runInContext('budget - activeTicks', s.c), start ? 0 : vm.runInContext('budget', s.c) - 10, label)
  }
  {
    // The block is gone from the server view but not yet from memory: retries must spend ticks, not spin.
    const s = scene()
    const blockAt = s.bot.blockAt
    let calls = 0
    s.bot.blockAt = point => {
      const block = blockAt.call(s.bot, point)
      if (point.toArray().join(',') === '1,66,0' && ++calls > 12) return { ...block, name: 'different_block' }
      return block
    }
    const step = await s.stair({ stairs: 1 }, 30)
    assert.ok(step.actual_ticks <= 30)
  }
  {
    const s = scene()
    await s.stair({ stairs: 1 })
    const hold = await s.wait()
    assert.equal(hold.reason, 'wait_completed')
    assert.equal(kinds(hold, 'safe_hold')[0].quantity, 20)
  }
  {
    const s = scene()
    await s.stair({ stairs: 1 })
    let tick = 0
    s.c.afterTick = bot => { if (++tick === 10) bot.health = 19 }
    const hold = await s.wait()
    assert.equal(hold.reason, 'observed_hazard', 'damage during the hold')
    assert.equal(hold.actual_ticks, 10)
    assert.equal(kinds(hold, 'safe_hold').length, 0)
  }
  {
    const s = scene()
    await s.stair({ stairs: 1 })
    const state = await s.observe()
    const cancelled = plain(await s.c.cancelSelection({ candidate_id: 'old', action_kind: 'stair_down', params: {}, max_ticks: 400,
      stop_rule_id: 'stair', source_obs_id: state.obs_id, description: 'stale' }))
    assert.equal(cancelled.cancelled, true)
    assert.equal(kinds(cancelled, 'safe_hold').length, 0, 'a cancellation wait is not a chosen hold')
  }
  // T07 tunnel: the same cut/walk/stop loop as the stairs, level.
  {
    const s = scene()
    const step = await s.tunnel({ cells: 8 })
    assert.equal(step.reason, 'tunnel_completed')
    assert.equal(step.stable_boundary, true)
    assert.deepEqual(step.observation.position.map(Math.floor), [8, 65, 0], 'eight cells east on the same level')
    assert.equal(kinds(step, 'tunneled').length, 8)
    assert.equal(kinds(step, 'descended').length, 0)
    assert.equal(kinds(step, 'mined').length, 16)
    assert.deepEqual(s.dug.slice(0, 4), [[1, 66, 0], [1, 65, 0], [2, 66, 0], [2, 65, 0]], 'top-down so each cut exposes the next cell')
    assert.ok(step.actual_ticks <= 400)
  }
  {
    const s = scene()
    const step = await s.tunnel({ cells: 1, height: 3 })
    assert.equal(step.reason, 'tunnel_completed')
    assert.deepEqual(s.dug, [[1, 67, 0], [1, 66, 0], [1, 65, 0]], 'the taller section cuts its head cell first')
  }
  {
    const baseline = await scene().tunnel({ cells: 2 })
    for (const hidden of ['diamond_ore', 'lava', 'water']) {
      const s = scene({ blocks: { '3,65,1': hidden } })
      const step = await s.tunnel({ cells: 2 })
      assert.equal(step.reason, 'tunnel_completed', hidden)
      assert.equal(step.actual_ticks, baseline.actual_ticks, hidden)
      assert.deepEqual(step.observation.position, baseline.observation.position, hidden)
      assert.equal(s.reads.has('3,65,1'), false, 'hidden wall cell never read')
    }
  }
  for (const [hidden, reason, stops] of [['diamond_ore', 'ore_exposed', ['diamond_ore']], ['iron_ore', 'ore_exposed', ['diamond_ore', 'iron_ore']],
    ['lava', 'observed_hazard', ['diamond_ore']], ['coal_ore', 'tunnel_completed', ['diamond_ore']]]) {
    const s = scene({ blocks: { '3,65,1': hidden } })
    const step = await s.tunnel({ cells: 8, stop_blocks: stops })
    assert.equal(step.reason, reason, hidden)
    if (reason !== 'tunnel_completed') {
      if (hidden !== 'lava') {
        assert.equal(kinds(step, 'exposed')[0].item, hidden, hidden)
        assert.deepEqual(kinds(step, 'exposed')[0].position, [3, 65, 1], hidden)
      }
      assert.ok(step.observation.position[0] < 3, 'stopped as the third cut opened it, without walking on: ' + hidden)
    } else assert.ok(step.observation.observed_map.some(cell => cell.block === 'coal_ore'), 'other ore stays on the map only')
    if (hidden === 'diamond_ore') {
      const next = await s.tunnel({ cells: 2 })
      assert.equal(next.reason, 'tunnel_completed', 'the same exposure must not stop again')
      assert.equal(s.dug.some(point => point.join(',') === '3,65,1'), false, 'no automatic turn or mining chain')
    }
  }
  {
    // G2 attempt 1: sand fell into the cell the bot had just entered; every later macro stopped in one tick.
    const s = scene()
    let fell = false
    s.c.afterTick = bot => {
      if (!fell && bot.entity.position.x >= 1.1) { fell = true; s.changed.set('1,65,0', 'sand') }
    }
    const buried = await s.tunnel({ cells: 2 })
    assert.equal(fell, true)
    assert.notEqual(buried.reason, 'tunnel_completed')
    const step = await s.tunnel({ cells: 1 })
    assert.equal(step.reason, 'tunnel_completed', 'the stair/tunnel cuts the refilled own cell first')
    assert.deepEqual(s.dug.slice(-3), [[1, 65, 0], [2, 66, 0], [2, 65, 0]])
    assert.equal(kinds(step, 'mined')[0].item, 'sand')
    assert.equal(step.stable_boundary, true)
    assert.deepEqual(step.observation.position.map(Math.floor), [2, 65, 0])
  }
  for (const [block, label, seen] of [['gravel', 'stair', true], ['stone', 'tunnel', true], ['sand', 'tunnel', false]]) {
    // Only a falling block over an observed floor is cut out; anything else stays an observed hazard with nothing cut.
    const s = scene({ blocks: seen ? {} : { '0,65,0': block } })
    if (seen) { await s.observe(); s.changed.set('0,65,0', block) }
    const step = label === 'stair' ? await s.stair() : await s.tunnel()
    if (block === 'gravel') {
      assert.equal(step.reason, 'stairs_completed')
      assert.deepEqual(s.dug[0], [0, 65, 0])
    } else {
      assert.equal(step.reason, 'observed_hazard', block)
      assert.ok(step.actual_ticks <= 1, block)
      assert.deepEqual(s.dug, [], block)
    }
  }
  {
    // #64: from a 1x2 corridor the ceiling hides the taller section's head cell; the stop is a failure, not a quiet stop.
    const s = scene({ blocks: { '0,67,0': 'stone' } })
    const step = await s.tunnel({ cells: 1, height: 3 })
    assert.equal(step.reason, 'cell_unobserved')
    assert.equal(step.actual_ticks, 1)
    assert.deepEqual(s.dug, [])
    assert.deepEqual(step.events.map(e => e.kind), ['failed', 'stopped'])
  }
  {
    const s = scene({ blocks: { '1,64,0': 'air', '1,63,0': 'air' } })
    const step = await s.tunnel({ cells: 1 })
    assert.equal(step.reason, 'unsafe_floor')
    assert.equal(step.observation.position[0], 0.5)
  }
  {
    const s = scene({ durability: 3 })
    const step = await s.tunnel({ cells: 4 })
    assert.equal(step.reason, 'tool_broken')
    assert.equal(kinds(step, 'mined').length, 3)
  }
  {
    const s = scene()
    vm.runInContext('activeTicks = budget - 10', s.c)
    const step = await s.tunnel({ cells: 8 }, 10)
    assert.equal(step.reason, 'active_tick_limit')
    assert.equal(step.truncated, true)
    assert.equal(step.actual_ticks, 10)
  }
  for (const [label, options, params] of [
    ['too many cells', {}, { cells: 9 }], ['no section', {}, { height: 4 }], ['diagonal', {}, { direction: [1, 1] }],
    ['diamond must stop', {}, { stop_blocks: ['iron_ore'] }], ['stair key', {}, { stairs: 1 }], ['needs a pickaxe', { tool: null }, {}]
  ]) {
    const s = scene(options)
    const step = await s.tunnel(params)
    assert.equal(step.reason, 'invalid_tunnel', label)
    assert.equal(step.invalid, true, label)
    assert.equal(step.actual_ticks, 1, label)
    assert.deepEqual(s.dug, [], label)
  }
  process.stdout.write(JSON.stringify({ passed: true }) + '\n')
}

module.exports = scene
if (require.main === module) main().catch(error => { console.error(error); process.exitCode = 1 })
