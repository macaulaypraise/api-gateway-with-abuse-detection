"""
Compress Redis TTLs to match simulated time.

The harness runs minutes of simulated traffic in seconds. The FakeClock moves
application time, but TTLs (EXPIRE, SET EX) tick on Redis's wall clock, so
without help a 300 s failure window would never expire during a run and v1
would look better than it is on low-and-slow attacks.

``shift_ttls(delta_ms)`` lowers every key's TTL by ``delta_ms`` and deletes
keys whose TTL would reach zero. The driver passes simulated time elapsed
minus real time elapsed, because Redis already subtracted the real part.
A negative delta (harness slower than simulated time) extends TTLs back; keys
that truly expired in that gap cannot be restored, so the driver reports the
worst lag it saw.

Uses KEYS inside a script: acceptable only on a dedicated eval database.
"""

from typing import Any

SHIFT_TTLS_LUA = """
local delta = tonumber(ARGV[1])
local expired, shifted = 0, 0
for _, k in ipairs(redis.call('KEYS', '*')) do
  local ttl = redis.call('PTTL', k)
  if ttl > 0 then
    local remaining = ttl - delta
    if remaining <= 0 then
      redis.call('DEL', k)
      expired = expired + 1
    else
      redis.call('PEXPIRE', k, remaining)
      shifted = shifted + 1
    end
  end
end
return {expired, shifted}
"""


class TtlShifter:
    def __init__(self, redis: Any) -> None:
        self._script = redis.register_script(SHIFT_TTLS_LUA)
        self.expired_total = 0

    async def shift(self, delta_ms: int) -> tuple[int, int]:
        if delta_ms == 0:
            return 0, 0
        expired, shifted = await self._script(keys=[], args=[delta_ms])
        self.expired_total += int(expired)
        return int(expired), int(shifted)
