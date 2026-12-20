import type { LatLon } from '../api/types'

export interface Place extends LatLon {
  name: string
  area: string
}

/**
 * The API has no place search, so common towns ship with the app; anywhere
 * else can be picked on the map. Whether a server has roads there is its to say.
 */
export const PLACES: Place[] = [
  { name: 'Delhi', area: 'Connaught Place', lat: 28.6315, lon: 77.2167 },
  { name: 'Chandigarh', area: 'Sector 17', lat: 30.741, lon: 76.7822 },
  { name: 'Ambala', area: 'Haryana', lat: 30.3782, lon: 76.7767 },
  { name: 'Karnal', area: 'Haryana', lat: 29.6857, lon: 76.9905 },
  { name: 'Panipat', area: 'Haryana', lat: 29.3909, lon: 76.9635 },
  { name: 'Sonipat', area: 'Haryana', lat: 28.9931, lon: 77.0151 },
  { name: 'Kurukshetra', area: 'Haryana', lat: 29.9695, lon: 76.8783 },
  { name: 'Gurugram', area: 'Haryana', lat: 28.4595, lon: 77.0266 },
  { name: 'Faridabad', area: 'Haryana', lat: 28.4089, lon: 77.3178 },
  { name: 'Rohtak', area: 'Haryana', lat: 28.8955, lon: 76.6066 },
  { name: 'Gohana', area: 'Haryana', lat: 29.138, lon: 76.702 },
  { name: 'Safidon', area: 'Haryana', lat: 29.406, lon: 76.67 },
  { name: 'Assandh', area: 'Haryana', lat: 29.521, lon: 76.606 },
  { name: 'Jind', area: 'Haryana', lat: 29.3159, lon: 76.3144 },
  { name: 'Kaithal', area: 'Haryana', lat: 29.8015, lon: 76.3996 },
  { name: 'Pehowa', area: 'Haryana', lat: 29.9794, lon: 76.5826 },
  { name: 'Narwana', area: 'Haryana', lat: 29.5996, lon: 76.1193 },
  { name: 'Hisar', area: 'Haryana', lat: 29.1492, lon: 75.7217 },
  { name: 'Sirsa', area: 'Haryana', lat: 29.5349, lon: 75.0289 },
  { name: 'Rewari', area: 'Haryana', lat: 28.1928, lon: 76.6239 },
  { name: 'Yamunanagar', area: 'Haryana', lat: 30.129, lon: 77.2674 },
  { name: 'Panchkula', area: 'Haryana', lat: 30.6942, lon: 76.8606 },
  { name: 'Patiala', area: 'Punjab', lat: 30.3398, lon: 76.3869 },
  { name: 'Rajpura', area: 'Punjab', lat: 30.4842, lon: 76.594 },
  { name: 'Ludhiana', area: 'Punjab', lat: 30.901, lon: 75.8573 },
  { name: 'Jalandhar', area: 'Punjab', lat: 31.326, lon: 75.5762 },
  { name: 'Amritsar', area: 'Punjab', lat: 31.634, lon: 74.8723 },
  { name: 'Bathinda', area: 'Punjab', lat: 30.211, lon: 74.9455 },
  { name: 'Pathankot', area: 'Punjab', lat: 32.2643, lon: 75.6421 },
  { name: 'Shimla', area: 'Himachal Pradesh', lat: 31.1048, lon: 77.1734 },
  { name: 'Solan', area: 'Himachal Pradesh', lat: 30.9045, lon: 77.0967 },
  { name: 'Jammu', area: 'Jammu and Kashmir', lat: 32.7266, lon: 74.857 },
  { name: 'Jaipur', area: 'Rajasthan', lat: 26.9124, lon: 75.7873 },
  { name: 'Alwar', area: 'Rajasthan', lat: 27.553, lon: 76.6346 },
  { name: 'Ajmer', area: 'Rajasthan', lat: 26.4499, lon: 74.6399 },
  { name: 'Bikaner', area: 'Rajasthan', lat: 28.0229, lon: 73.3119 },
  { name: 'Bharatpur', area: 'Rajasthan', lat: 27.2152, lon: 77.4938 },
  { name: 'Jodhpur', area: 'Rajasthan', lat: 26.2389, lon: 73.0243 },
  { name: 'Udaipur', area: 'Rajasthan', lat: 24.5854, lon: 73.7125 },
  { name: 'Kota', area: 'Rajasthan', lat: 25.2138, lon: 75.8648 },
  { name: 'Noida', area: 'Uttar Pradesh', lat: 28.5355, lon: 77.391 },
  { name: 'Ghaziabad', area: 'Uttar Pradesh', lat: 28.6692, lon: 77.4538 },
  { name: 'Meerut', area: 'Uttar Pradesh', lat: 28.9845, lon: 77.7064 },
  { name: 'Saharanpur', area: 'Uttar Pradesh', lat: 29.964, lon: 77.546 },
  { name: 'Mathura', area: 'Uttar Pradesh', lat: 27.4924, lon: 77.6737 },
  { name: 'Agra', area: 'Uttar Pradesh', lat: 27.1767, lon: 78.0081 },
  { name: 'Aligarh', area: 'Uttar Pradesh', lat: 27.8974, lon: 78.088 },
  { name: 'Firozabad', area: 'Uttar Pradesh', lat: 27.1592, lon: 78.3957 },
  { name: 'Etawah', area: 'Uttar Pradesh', lat: 26.7855, lon: 79.015 },
  { name: 'Moradabad', area: 'Uttar Pradesh', lat: 28.8386, lon: 78.7733 },
  { name: 'Bareilly', area: 'Uttar Pradesh', lat: 28.367, lon: 79.4304 },
  { name: 'Lucknow', area: 'Uttar Pradesh', lat: 26.8467, lon: 80.9462 },
  { name: 'Kanpur', area: 'Uttar Pradesh', lat: 26.4499, lon: 80.3319 },
  { name: 'Jhansi', area: 'Uttar Pradesh', lat: 25.4484, lon: 78.5685 },
  { name: 'Prayagraj', area: 'Uttar Pradesh', lat: 25.4358, lon: 81.8463 },
  { name: 'Varanasi', area: 'Uttar Pradesh', lat: 25.3176, lon: 82.9739 },
  { name: 'Ayodhya', area: 'Uttar Pradesh', lat: 26.7922, lon: 82.1998 },
  { name: 'Gorakhpur', area: 'Uttar Pradesh', lat: 26.7606, lon: 83.3732 },
  { name: 'Dehradun', area: 'Uttarakhand', lat: 30.3165, lon: 78.0322 },
  { name: 'Haridwar', area: 'Uttarakhand', lat: 29.9457, lon: 78.1642 },
  { name: 'Rishikesh', area: 'Uttarakhand', lat: 30.0869, lon: 78.2676 },
  { name: 'Haldwani', area: 'Uttarakhand', lat: 29.2183, lon: 79.513 },
  { name: 'Gwalior', area: 'Madhya Pradesh', lat: 26.2183, lon: 78.1828 },
  { name: 'Mumbai', area: 'Maharashtra', lat: 18.9438, lon: 72.8353 },
  { name: 'Pune', area: 'Maharashtra', lat: 18.5286, lon: 73.8746 },
  { name: 'Nagpur', area: 'Maharashtra', lat: 21.1458, lon: 79.0882 },
  { name: 'Nashik', area: 'Maharashtra', lat: 19.9975, lon: 73.7898 },
  { name: 'Bengaluru', area: 'Karnataka', lat: 12.9766, lon: 77.5993 },
  { name: 'Mysuru', area: 'Karnataka', lat: 12.3052, lon: 76.6552 },
  { name: 'Mangaluru', area: 'Karnataka', lat: 12.8698, lon: 74.8431 },
  { name: 'Hubballi', area: 'Karnataka', lat: 15.3505, lon: 75.1385 },
  { name: 'Chennai', area: 'Tamil Nadu', lat: 13.0823, lon: 80.2755 },
  { name: 'Coimbatore', area: 'Tamil Nadu', lat: 11.0018, lon: 76.9628 },
  { name: 'Madurai', area: 'Tamil Nadu', lat: 9.9252, lon: 78.1198 },
  { name: 'Hyderabad', area: 'Telangana', lat: 17.385, lon: 78.4867 },
  { name: 'Vijayawada', area: 'Andhra Pradesh', lat: 16.5175, lon: 80.6198 },
  { name: 'Visakhapatnam', area: 'Andhra Pradesh', lat: 17.7231, lon: 83.3013 },
  { name: 'Kochi', area: 'Kerala', lat: 9.9816, lon: 76.2999 },
  { name: 'Thiruvananthapuram', area: 'Kerala', lat: 8.4875, lon: 76.9525 },
  { name: 'Panaji', area: 'Goa', lat: 15.4989, lon: 73.8278 },
  { name: 'Ahmedabad', area: 'Gujarat', lat: 23.0258, lon: 72.5873 },
  { name: 'Surat', area: 'Gujarat', lat: 21.1959, lon: 72.8302 },
  { name: 'Vadodara', area: 'Gujarat', lat: 22.3072, lon: 73.1812 },
  { name: 'Rajkot', area: 'Gujarat', lat: 22.3039, lon: 70.8022 },
  { name: 'Bhopal', area: 'Madhya Pradesh', lat: 23.2599, lon: 77.4126 },
  { name: 'Indore', area: 'Madhya Pradesh', lat: 22.7196, lon: 75.8577 },
  { name: 'Raipur', area: 'Chhattisgarh', lat: 21.2514, lon: 81.6296 },
  { name: 'Bhubaneswar', area: 'Odisha', lat: 20.2705, lon: 85.8334 },
  { name: 'Kolkata', area: 'West Bengal', lat: 22.5726, lon: 88.3639 },
  { name: 'Siliguri', area: 'West Bengal', lat: 26.7271, lon: 88.3953 },
  { name: 'Patna', area: 'Bihar', lat: 25.6093, lon: 85.1376 },
  { name: 'Ranchi', area: 'Jharkhand', lat: 23.3441, lon: 85.3096 },
  { name: 'Guwahati', area: 'Assam', lat: 26.1445, lon: 91.7362 },
  { name: 'Port Blair', area: 'Andaman and Nicobar Islands', lat: 11.6683, lon: 92.7378 },
]

export function metresBetween(a: LatLon, b: LatLon): number {
  const rad = Math.PI / 180
  const x = (b.lon - a.lon) * rad * Math.cos(((a.lat + b.lat) / 2) * rad)
  const y = (b.lat - a.lat) * rad
  return Math.hypot(x, y) * 6_371_000
}

export function nearestPlace(point: LatLon, withinM: number): Place | null {
  let best: Place | null = null
  let bestDistance = withinM
  for (const place of PLACES) {
    const d = metresBetween(point, place)
    if (d < bestDistance) {
      best = place
      bestDistance = d
    }
  }
  return best
}

export function placeFromPoint(point: LatLon, name?: string): Place {
  const near = nearestPlace(point, 15_000)
  const coordinates = `${point.lat.toFixed(4)}, ${point.lon.toFixed(4)}`
  return {
    lat: Number(point.lat.toFixed(5)),
    lon: Number(point.lon.toFixed(5)),
    name: name ?? (near ? `Point near ${near.name}` : 'Point on map'),
    area: coordinates,
  }
}

export function searchPlaces(query: string): Place[] {
  const q = query.trim().toLowerCase()
  if (!q) return PLACES.slice(0, 6)
  const starts = PLACES.filter((p) => p.name.toLowerCase().startsWith(q))
  const contains = PLACES.filter((p) => !starts.includes(p) && `${p.name} ${p.area}`.toLowerCase().includes(q))
  return [...starts, ...contains].slice(0, 7)
}
