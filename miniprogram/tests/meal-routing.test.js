const test = require('node:test')
const assert = require('node:assert/strict')
let page
global.Page = config => { page = config }
global.wx = { getStorageSync: () => '' }
require('../pages/itinerary/index.js')
const api = require('../utils/api')
function setup() {
  const items = [
    {item_id:'a', name:'甲秀楼', latitude:26.57,longitude:106.71, activity:'attraction', place_id:'a'},
    {item_id:'m', name:'晚餐待定', activity:'dinner'},
    {item_id:'b', name:'福朋喜来登酒店', latitude:26.57,longitude:106.73, activity:'hotel',place_id:'b'}
  ]
  page.data = {days:[{dayId:'day_2',raw:{day_number:2,city:'贵阳市',items}}], tripId:'trip', currentDay:0}
  page.setData = function(changes) {
    for (const [k,v] of Object.entries(changes)) {
      if (k.includes('.')) this.data.mealPicker[k.split('.')[1]]=v
      else this.data[k]=v
    }
  }
  page._overview = {route_segments_by_day:{day_2:[{status:'REAL_ROUTE',duration_minutes:18,travel_mode:'DRIVE',
    from_item_id:'a',to_item_id:'b',polyline:[{lat:26.57,lng:106.71},{lat:26.57,lng:106.73}]}]}}
}
test('timeline and map both bridge an unselected meal once',()=>{
  setup()
  page.renderDay(0)
  assert.match(page.data.dayEntries[0].transit.text,/甲秀楼 → 福朋喜来登酒店.*18/)
  assert.equal(page.data.dayEntries[1].transit,null)
  assert.equal(page.data.polyline.length,1)
  assert.equal(page.data.markers.length,2)
})
test('restaurant search scopes by item and back keeps the placeholder',async()=>{
  setup()
  api.mealOptions = async (...args) => {
    assert.deepEqual(args.slice(0,3),['trip','day_2','m'])
    return {results:[{name:'但家香酥鸭',before_km:1,after_km:2}]}
  }
  await page.openMeal({currentTarget:{dataset:{id:'m'}}})
  assert.match(page.data.mealPicker.rows[0].distance,/下一站/)
  page.closeMeal()
  assert.equal(page.data.mealPicker,null)
  assert.equal(page.data.days[0].raw.items[1].name,'晚餐待定')
})
