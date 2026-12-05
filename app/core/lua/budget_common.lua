-- Shared helpers for the budget scripts. Prepended to each script when it is
-- loaded (Redis has no include). Keys, in order, for every budget script:
--   KEYS[1] state    hash   used, reserved, window, limit
--   KEYS[2] leases   zset   lease id -> expiry (ms)
--   KEYS[3] amounts  hash   lease id -> reserved amount
--   KEYS[4] settled  zset   settled lease id -> marker expiry (ms)
-- All four share one hash tag, so a script touches one cluster slot.

-- Redis time in ms, unless the caller supplied one (tests and eval only).
local function now_ms(override)
  if override ~= nil and override ~= '' then
    return tonumber(override)
  end
  local t = redis.call('TIME')
  return tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end

-- Remove leases past expiry and return how much they had reserved.
local function reclaim(leases_key, amounts_key, now)
  local ids = redis.call('ZRANGEBYSCORE', leases_key, '-inf', now)
  local total = 0
  for _, id in ipairs(ids) do
    total = total + (tonumber(redis.call('HGET', amounts_key, id)) or 0)
    redis.call('HDEL', amounts_key, id)
  end
  if #ids > 0 then
    redis.call('ZREMRANGEBYSCORE', leases_key, '-inf', now)
  end
  return total, #ids
end

-- Read state and roll to the current fixed window when time has passed it.
-- Rolling zeroes `used` (debt does not carry over) but keeps `reserved`:
-- leases opened in the old window still hold budget until they settle.
local function load_state(state_key, window_ms, now)
  local v = redis.call('HMGET', state_key, 'used', 'reserved', 'window', 'limit')
  local used = tonumber(v[1]) or 0
  local reserved = tonumber(v[2]) or 0
  local window = tonumber(v[3])
  local limit = tonumber(v[4])
  local current = math.floor(now / window_ms)
  local rolled = 0
  if window ~= current then
    if window ~= nil then rolled = 1 end
    used = 0
    window = current
  end
  if reserved < 0 then reserved = 0 end
  return used, reserved, window, limit, rolled
end

local function save_state(used, reserved, window, limit, retention_ms)
  redis.call('HSET', KEYS[1], 'used', used, 'reserved', reserved, 'window', window)
  if limit ~= nil then
    redis.call('HSET', KEYS[1], 'limit', limit)
  end
  for i = 1, 4 do
    redis.call('PEXPIRE', KEYS[i], retention_ms)
  end
end
