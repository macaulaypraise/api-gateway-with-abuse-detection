-- Reserve `amount` against a budget, or refuse.
-- ARGV: lease_id, amount, limit, lease_ttl_ms, window_ms, retention_ms, now_override
-- Returns: {granted, used, reserved, limit, expires_or_window_end_ms,
--           reclaimed_amount, reclaimed_count, now_ms, already_existed}
local lease_id = ARGV[1]
local amount = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local ttl_ms = tonumber(ARGV[4])
local window_ms = tonumber(ARGV[5])
local retention_ms = tonumber(ARGV[6])
local now = now_ms(ARGV[7])

local reclaimed, reclaimed_count = reclaim(KEYS[2], KEYS[3], now)
local used, reserved, window = load_state(KEYS[1], window_ms, now)
reserved = math.max(reserved - reclaimed, 0)

-- Retried reserve with the same id: return the live lease, reserve nothing new.
local existing = redis.call('ZSCORE', KEYS[2], lease_id)
if existing then
  save_state(used, reserved, window, limit, retention_ms)
  return {1, used, reserved, limit, tonumber(existing), reclaimed, reclaimed_count, now, 1}
end

-- The invariant: used + reserved never exceeds limit because of a reservation.
-- (`used` alone can exceed it when actual usage beats the estimate.)
if used + reserved + amount > limit then
  save_state(used, reserved, window, limit, retention_ms)
  return {0, used, reserved, limit, (window + 1) * window_ms, reclaimed, reclaimed_count, now, 0}
end

reserved = reserved + amount
local expires = now + ttl_ms
redis.call('ZADD', KEYS[2], expires, lease_id)
redis.call('HSET', KEYS[3], lease_id, amount)
save_state(used, reserved, window, limit, retention_ms)
return {1, used, reserved, limit, expires, reclaimed, reclaimed_count, now, 0}
