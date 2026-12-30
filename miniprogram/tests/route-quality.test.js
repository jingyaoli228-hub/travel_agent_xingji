const test = require('node:test')
const assert = require('node:assert/strict')
const { validRoute, minutesLabel } = require('../utils/route-quality')

test('1033 minute Beijing to Hangzhou route is rejected for Hangzhou itinerary', () => {
  const left = { latitude: 30.276752, longitude: 120.193049 }
  const right = { latitude: 30.274081, longitude: 120.205618 }
  const route = { status: 'REAL_ROUTE', duration_minutes: 1033,
    polyline: [{ lat: 39.898029, lng: 116.37529 }, { lat: 30.274309, lng: 120.206833 }] }
  assert.equal(validRoute(route, left, right), false)
  assert.equal(minutesLabel(1033), '17 小时 13 分钟')
})

test('local route is drawable and time is readable', () => {
  const left = { latitude: 30.276752, longitude: 120.193049 }
  const right = { latitude: 30.274081, longitude: 120.205618 }
  const route = { status: 'REAL_ROUTE', duration_minutes: 34.5,
    polyline: [{ lat: 30.276752, lng: 120.193049 }, { lat: 30.274081, lng: 120.205618 }] }
  assert.equal(validRoute(route, left, right), true)
  assert.equal(minutesLabel(route.duration_minutes), '35 分钟')
})
