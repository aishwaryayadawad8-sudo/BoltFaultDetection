from flask import Flask, render_template, request, jsonify, Response
import cv2
import numpy as np
from PIL import Image
import base64
import io
import json
from ultralytics import YOLO
import threading
import time
import serial

app = Flask(__name__)

# Global variables
model = None
camera = None
camera_running = False
auto_capture_running = False
auto_capture_thread = None
selected_camera_index = 0
detection_counts = {'good': 0, 'defective': 0, 'total': 0}
latest_detection_data = {}

# Arduino Serial Communication
arduino_serial = None
arduino_connected = False
arduino_port = 'COM4'  # Default port
arduino_enabled = False

def load_model():
    """Load the YOLO model"""
    global model
    try:
        model = YOLO('bestFinal.pt')
        print(f"Model loaded successfully! Classes: {model.names}")
        return True
    except Exception as e:
        print(f"Failed to load model: {e}")
        return False

def connect_arduino(port='COM4'):
    """Connect to Arduino via serial"""
    global arduino_serial, arduino_connected
    try:
        arduino_serial = serial.Serial(port, 9600, timeout=1)
        time.sleep(2)  # Wait for connection
        arduino_connected = True
        print(f"✅ Connected to Arduino on {port}")
        return True
    except Exception as e:
        arduino_connected = False
        print(f"❌ Failed to connect to Arduino on {port}: {e}")
        return False

def disconnect_arduino():
    """Disconnect from Arduino"""
    global arduino_serial, arduino_connected
    if arduino_serial:
        try:
            arduino_serial.close()
            arduino_connected = False
            print("🛑 Disconnected from Arduino")
            return True
        except Exception as e:
            print(f"Error disconnecting Arduino: {e}")
            return False
    return True

def send_to_arduino(signal):
    """Send signal to Arduino"""
    global arduino_serial, arduino_connected, arduino_enabled
    
    if not arduino_enabled or not arduino_connected or not arduino_serial:
        return False
    
    try:
        if signal == "HIGH":
            arduino_serial.write(b"HIGH\n")
            print("⚠️ Defective bolt detected — Sent HIGH to Arduino")
        else:
            arduino_serial.write(b"LOW\n")
            print("✅ All bolts OK — Sent LOW to Arduino")
        return True
    except Exception as e:
        print(f"Error sending to Arduino: {e}")
        arduino_connected = False
        return False

def detect_cameras():
    """Detect available cameras"""
    available_cameras = []
    for i in range(5):
        cap = cv2.VideoCapture(i)
        if cap.isOpened():
            ret, _ = cap.read()
            if ret:
                available_cameras.append(i)
            cap.release()
    return available_cameras

def process_frame(frame):
    """Process frame and return results"""
    global model
    if model is None:
        return frame, "Model not loaded", 0.0, 0, 0
    
    try:
        results = model(frame, verbose=False)
        
        good_count = 0
        defective_count = 0
        max_confidence = 0.0
        best_prediction = "No Detection"
        defect_detected = False
        
        if results and len(results) > 0:
            result = results[0]
            if result.boxes is not None and len(result.boxes) > 0:
                for box in result.boxes:
                    x1, y1, x2, y2 = box.xyxy[0].cpu().numpy()
                    confidence = box.conf[0].cpu().numpy()
                    class_id = int(box.cls[0].cpu().numpy())
                    
                    if confidence > 0.5:
                        class_name = model.names[class_id]
                        
                        # Count detections
                        if "Good_Bolt" in class_name:
                            good_count += 1
                        elif "Defective_Bolt" in class_name:
                            defective_count += 1
                            defect_detected = True  # Mark defect found
                        
                        # Track best prediction
                        if confidence > max_confidence:
                            max_confidence = confidence
                            best_prediction = class_name
                        
                        # Draw bounding box
                        color = (0, 255, 0) if "Good_Bolt" in class_name else (0, 0, 255)
                        cv2.rectangle(frame, (int(x1), int(y1)), (int(x2), int(y2)), color, 3)
                        
                        # Draw label
                        label = f"{class_name}: {confidence:.2f}"
                        cv2.putText(frame, label, (int(x1), int(y1) - 10), 
                                  cv2.FONT_HERSHEY_SIMPLEX, 0.7, color, 2)
        
        # 🧩 Send signal to Arduino based on detection
        if defect_detected:
            send_to_arduino("HIGH")
        else:
            send_to_arduino("LOW")
        
        return frame, best_prediction, max_confidence, good_count, defective_count
        
    except Exception as e:
        return frame, f"Error: {str(e)}", 0.0, 0, 0

def frame_to_base64(frame):
    """Convert frame to base64 string"""
    _, buffer = cv2.imencode('.jpg', frame)
    frame_base64 = base64.b64encode(buffer).decode('utf-8')
    return f"data:image/jpeg;base64,{frame_base64}"

@app.route('/')
def index():
    """Main page"""
    available_cameras = detect_cameras()
    return render_template('index.html', cameras=available_cameras)

@app.route('/capture', methods=['POST'])
def capture():
    """Capture single frame from camera"""
    global detection_counts
    
    camera_index = int(request.json.get('camera_index', 0))
    
    # Try to capture frame
    cap = cv2.VideoCapture(camera_index)
    if not cap.isOpened():
        return jsonify({'error': 'Failed to open camera'})
    
    ret, frame = cap.read()
    cap.release()
    
    if not ret:
        return jsonify({'error': 'Failed to capture frame'})
    
    # Process frame
    processed_frame, prediction, confidence, good_new, defective_new = process_frame(frame)
    
    # Update counters
    detection_counts['good'] += good_new
    detection_counts['defective'] += defective_new
    detection_counts['total'] += (good_new + defective_new)
    
    # Convert frames to base64
    original_b64 = frame_to_base64(frame)
    processed_b64 = frame_to_base64(processed_frame)
    
    return jsonify({
        'original_image': original_b64,
        'processed_image': processed_b64,
        'prediction': prediction,
        'confidence': float(confidence),
        'good_count': good_new,
        'defective_count': defective_new,
        'total_good': detection_counts['good'],
        'total_defective': detection_counts['defective'],
        'total_count': detection_counts['total']
    })

@app.route('/upload', methods=['POST'])
def upload():
    """Upload and process image"""
    global detection_counts
    
    if 'file' not in request.files:
        return jsonify({'error': 'No file uploaded'})
    
    file = request.files['file']
    if file.filename == '':
        return jsonify({'error': 'No file selected'})
    
    try:
        # Read uploaded image
        image = Image.open(file.stream)
        frame = cv2.cvtColor(np.array(image), cv2.COLOR_RGB2BGR)
        
        # Process frame
        processed_frame, prediction, confidence, good_new, defective_new = process_frame(frame)
        
        # Update counters
        detection_counts['good'] += good_new
        detection_counts['defective'] += defective_new
        detection_counts['total'] += (good_new + defective_new)
        
        # Convert frames to base64
        original_b64 = frame_to_base64(frame)
        processed_b64 = frame_to_base64(processed_frame)
        
        return jsonify({
            'original_image': original_b64,
            'processed_image': processed_b64,
            'prediction': prediction,
            'confidence': float(confidence),
            'good_count': good_new,
            'defective_count': defective_new,
            'total_good': detection_counts['good'],
            'total_defective': detection_counts['defective'],
            'total_count': detection_counts['total']
        })
        
    except Exception as e:
        return jsonify({'error': f'Failed to process image: {str(e)}'})

@app.route('/reset_counters', methods=['POST'])
def reset_counters():
    """Reset detection counters"""
    global detection_counts
    detection_counts = {'good': 0, 'defective': 0, 'total': 0}
    return jsonify({'success': True, 'message': 'Counters reset'})

@app.route('/test_camera', methods=['POST'])
def test_camera():
    """Test if camera is working"""
    camera_index = int(request.json.get('camera_index', 0))
    
    cap = cv2.VideoCapture(camera_index)
    if cap.isOpened():
        ret, frame = cap.read()
        cap.release()
        if ret:
            return jsonify({'success': True, 'message': f'Camera {camera_index} is working'})
    
    return jsonify({'success': False, 'message': f'Camera {camera_index} not working'})

def auto_capture_loop():
    """Auto capture loop that runs every 5 seconds"""
    global auto_capture_running, selected_camera_index, detection_counts, latest_detection_data
    
    while auto_capture_running:
        try:
            # Capture frame
            cap = cv2.VideoCapture(selected_camera_index)
            if cap.isOpened():
                ret, frame = cap.read()
                cap.release()
                
                if ret:
                    # Process frame
                    processed_frame, prediction, confidence, good_new, defective_new = process_frame(frame)
                    
                    # Update counters
                    detection_counts['good'] += good_new
                    detection_counts['defective'] += defective_new
                    detection_counts['total'] += (good_new + defective_new)
                    
                    # Store latest detection data
                    latest_detection_data = {
                        'original_image': frame_to_base64(frame),
                        'processed_image': frame_to_base64(processed_frame),
                        'prediction': prediction,
                        'confidence': float(confidence),
                        'good_count': good_new,
                        'defective_count': defective_new,
                        'total_good': detection_counts['good'],
                        'total_defective': detection_counts['defective'],
                        'total_count': detection_counts['total'],
                        'timestamp': time.time()
                    }
                    
                    print(f"Auto-detection: {prediction} (Confidence: {confidence:.2f})")
            
        except Exception as e:
            print(f"Auto capture error: {e}")
        
        # Wait 0.7 seconds before next capture
        time.sleep(0.7)

@app.route('/start_auto_capture', methods=['POST'])
def start_auto_capture():
    """Start automatic capture every 5 seconds"""
    global auto_capture_running, auto_capture_thread, selected_camera_index
    
    if auto_capture_running:
        return jsonify({'error': 'Auto capture already running'})
    
    camera_index = int(request.json.get('camera_index', 0))
    selected_camera_index = camera_index
    
    # Test camera first
    cap = cv2.VideoCapture(camera_index)
    if not cap.isOpened():
        return jsonify({'error': f'Failed to open camera {camera_index}'})
    
    ret, _ = cap.read()
    cap.release()
    
    if not ret:
        return jsonify({'error': f'Camera {camera_index} not responding'})
    
    # Start auto capture thread
    auto_capture_running = True
    auto_capture_thread = threading.Thread(target=auto_capture_loop, daemon=True)
    auto_capture_thread.start()
    
    return jsonify({'success': True, 'message': f'Auto capture started on camera {camera_index} (every 0.7 seconds)'})

@app.route('/stop_auto_capture', methods=['POST'])
def stop_auto_capture():
    """Stop automatic capture"""
    global auto_capture_running, auto_capture_thread
    
    if not auto_capture_running:
        return jsonify({'error': 'Auto capture not running'})
    
    auto_capture_running = False
    
    # Wait for thread to finish
    if auto_capture_thread:
        auto_capture_thread.join(timeout=1)
    
    return jsonify({'success': True, 'message': 'Auto capture stopped'})

@app.route('/get_latest_detection')
def get_latest_detection():
    """Get latest detection data from auto capture"""
    global latest_detection_data
    
    if latest_detection_data:
        return jsonify(latest_detection_data)
    else:
        return jsonify({'error': 'No detection data available'})

@app.route('/get_status')
def get_status():
    """Get current system status"""
    return jsonify({
        'auto_capture_running': auto_capture_running,
        'selected_camera': selected_camera_index,
        'counts': detection_counts
    })

@app.route('/connect_arduino', methods=['POST'])
def connect_arduino_route():
    """Connect to Arduino"""
    global arduino_enabled, arduino_port
    
    port = request.json.get('port', 'COM4')
    arduino_port = port
    
    if connect_arduino(port):
        arduino_enabled = True
        return jsonify({'success': True, 'message': f'Connected to Arduino on {port}'})
    else:
        return jsonify({'success': False, 'message': f'Failed to connect to Arduino on {port}'})

@app.route('/disconnect_arduino', methods=['POST'])
def disconnect_arduino_route():
    """Disconnect from Arduino"""
    global arduino_enabled
    
    if disconnect_arduino():
        arduino_enabled = False
        return jsonify({'success': True, 'message': 'Disconnected from Arduino'})
    else:
        return jsonify({'success': False, 'message': 'Failed to disconnect from Arduino'})

@app.route('/toggle_arduino', methods=['POST'])
def toggle_arduino():
    """Enable/disable Arduino communication"""
    global arduino_enabled
    
    enable = request.json.get('enable', False)
    arduino_enabled = enable
    
    status = "enabled" if enable else "disabled"
    return jsonify({'success': True, 'message': f'Arduino communication {status}', 'enabled': arduino_enabled})

@app.route('/test_arduino', methods=['POST'])
def test_arduino():
    """Test Arduino connection by sending a test signal"""
    if not arduino_connected:
        return jsonify({'success': False, 'message': 'Arduino not connected'})
    
    test_signal = request.json.get('signal', 'HIGH')
    
    if send_to_arduino(test_signal):
        return jsonify({'success': True, 'message': f'Test signal {test_signal} sent successfully'})
    else:
        return jsonify({'success': False, 'message': 'Failed to send test signal'})

@app.route('/get_arduino_status')
def get_arduino_status():
    """Get Arduino connection status"""
    return jsonify({
        'connected': arduino_connected,
        'enabled': arduino_enabled,
        'port': arduino_port
    })

@app.route('/get_counts')
def get_counts():
    """Get current detection counts"""
    return jsonify(detection_counts)

if __name__ == '__main__':
    # Load model on startup
    if load_model():
        print("Starting Flask app...")
        app.run(debug=True, host='0.0.0.0', port=5000)
    else:
        print("Failed to load model. Exiting...")