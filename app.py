import os
from flask import Flask, jsonify, render_template

app = Flask(__name__, static_folder="static", template_folder="templates")

CAMERAS = [
    {"id": 1, "name": "Times Square", "city": "New York, USA", "lat": 40.7580, "lng": -73.9855, "category": "Город", "youtube_id": "4got9x5z8g0", "status": "online"},
    {"id": 2, "name": "Shibuya Crossing", "city": "Tokyo, Japan", "lat": 35.6595, "lng": 139.7005, "category": "Город", "youtube_id": "j5q4f9g5g8Q", "status": "online"},
    {"id": 3, "name": "Abbey Road", "city": "London, UK", "lat": 51.5320, "lng": -0.1779, "category": "Улица", "youtube_id": "Lxqcg1K1ewE", "status": "online"},
    {"id": 4, "name": "Eiffel Tower", "city": "Paris, France", "lat": 48.8584, "lng": 2.2945, "category": "Панорама", "youtube_id": "OzYp4NRZlwQ", "status": "online"},
    {"id": 5, "name": "Marina Bay", "city": "Singapore", "lat": 1.2834, "lng": 103.8607, "category": "Панорама", "youtube_id": "1-iS7LArMPA", "status": "online"},
    {"id": 6, "name": "Copacabana", "city": "Rio de Janeiro, Brazil", "lat": -22.9711, "lng": -43.1822, "category": "Пляж", "youtube_id": "5F4Xx9Yw9xg", "status": "online"},
    {"id": 7, "name": "Old Town Square", "city": "Prague, Czechia", "lat": 50.0875, "lng": 14.4213, "category": "Площадь", "youtube_id": "eKFTSSKCzWA", "status": "online"},
    {"id": 8, "name": "Grand Canal", "city": "Venice, Italy", "lat": 45.4408, "lng": 12.3155, "category": "Вода", "youtube_id": "4pu7j5x7s0I", "status": "online"},
    {"id": 9, "name": "Central Park", "city": "New York, USA", "lat": 40.7829, "lng": -73.9654, "category": "Парк", "youtube_id": "d7a7Wz6v3mA", "status": "online"},
    {"id": 10, "name": "Northern Lights", "city": "Abisko, Sweden", "lat": 68.3585, "lng": 18.7810, "category": "Природа", "youtube_id": "g5vG9k5b7gU", "status": "online"},
]

@app.get("/")
def index():
    return render_template("index.html")

@app.get("/api/cameras")
def cameras():
    return jsonify({"ok": True, "count": len(CAMERAS), "cameras": CAMERAS})

@app.get("/health")
def health():
    return jsonify({"ok": True, "service": "apex-web"})

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
