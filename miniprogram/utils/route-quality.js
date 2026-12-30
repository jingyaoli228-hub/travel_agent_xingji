function distanceMeters(a, b) {
  const lat1 = Number(a.latitude != null ? a.latitude : a.lat)
  const lng1 = Number(a.longitude != null ? a.longitude : a.lng)
  const lat2 = Number(b.latitude != null ? b.latitude : b.lat)
  const lng2 = Number(b.longitude != null ? b.longitude : b.lng)
  if (![lat1, lng1, lat2, lng2].every(Number.isFinite)) return Infinity
  const rad = Math.PI / 180
  const dLat = (lat2 - lat1) * rad
  const dLng = (lng2 - lng1) * rad
  const value = Math.sin(dLat / 2) ** 2 + Math.cos(lat1 * rad) * Math.cos(lat2 * rad) * Math.sin(dLng / 2) ** 2
  return 12742000 * Math.asin(Math.min(1, Math.sqrt(value)))
}

function validRoute(route, left, right) {
  if (!route || route.status !== 'REAL_ROUTE' || !(Number(route.duration_minutes) > 0)) return false
  const points = route.polyline || []
  if (points.length < 2 || !left || !right) return false
  if (distanceMeters(points[0], left) > 2000 || distanceMeters(points[points.length - 1], right) > 2000) return false
  if (points.some(point => distanceMeters(point, left) > 100000)) return false
  for (let index = 1; index < points.length; index += 1) {
    if (distanceMeters(points[index - 1], points[index]) > 10000) return false
  }
  return true
}

function minutesLabel(value) {
  const minutes = Math.round(Number(value) || 0)
  if (minutes < 60) return `${minutes} 分钟`
  const hours = Math.floor(minutes / 60)
  const rest = minutes % 60
  return rest ? `${hours} 小时 ${rest} 分钟` : `${hours} 小时`
}

module.exports = { distanceMeters, validRoute, minutesLabel }
