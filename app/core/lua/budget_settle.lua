-- Settle a lease: swap its reservation for the actual amount used.
-- Release is a settle with actual = 0.
-- ARGV: lease_id, actual, window_ms, retention_ms, now_override
-- Returns: {status, used, reserved, limit_or_-1, released, charged,
--           reclaimed_amount, reclaimed_count}
-- status: 'settled'   live lease swapped for actual
--         'duplicate' already settled; nothing changes
--         'late'      lease expired and was reclaimed (or never existed);
--                     actual is charged to the current window as debt
local lease_id = ARGV[1]
local actual = tonumber(ARGV[2])
local window_ms = tonumber(ARGV[3])
local retention_ms = tonumber(ARGV[4])
local now = now_ms(ARGV[5])

local reclaimed, reclaimed_count = reclaim(KEYS[2], KEYS[3], now)
local used, reserved, window, limit = load_state(KEYS[1], window_ms, now)
reserved = math.max(reserved - reclaimed, 0)
redis.call('ZREMRANGEBYSCORE', KEYS[4], '-inf', now)  -- drop old markers

local status
local released = 0
local charged = 0
local amount = tonumber(redis.call('HGET', KEYS[3], lease_id))
if amount then
  redis.call('HDEL', KEYS[3], lease_id)
  redis.call('ZREM', KEYS[2], lease_id)
  reserved = math.max(reserved - amount, 0)
  used = used + actual
  released = amount
  charged = actual
  status = 'settled'
elseif redis.call('ZSCORE', KEYS[4], lease_id) then
  status = 'duplicate'
else
  used = used + actual
  charged = actual
  status = 'late'
end

if status ~= 'duplicate' then
  redis.call('ZADD', KEYS[4], now + retention_ms, lease_id)
end
save_state(used, reserved, window, limit, retention_ms)
return {status, used, reserved, limit or -1, released, charged, reclaimed, reclaimed_count}
