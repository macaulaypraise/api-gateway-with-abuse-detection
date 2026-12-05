-- Fixed-window counter: increment, and start the window on the first hit.
-- KEYS[1] counter key   ARGV[1] window length in ms
-- Returns {count, remaining_ms}. Expiry runs on Redis time.
local n = redis.call('INCR', KEYS[1])
if n == 1 then
  redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[1]))
end
local ttl = redis.call('PTTL', KEYS[1])
if ttl < 0 then
  -- Key lost its TTL (should not happen); restart the window rather than
  -- counting forever.
  redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[1]))
  ttl = tonumber(ARGV[1])
end
return {n, ttl}
