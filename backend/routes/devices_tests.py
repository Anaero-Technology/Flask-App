from flask import Blueprint, request, jsonify, send_file, current_app, has_app_context
from flask_jwt_extended import jwt_required, get_jwt_identity
from sqlalchemy import or_
from database.models import *
from utils.auth import require_role, log_audit
from device_manager import DeviceManager
from werkzeug.utils import secure_filename
import io
import re
import serial.tools.list_ports
from utils.errors import internal_error
from utils.system_time import is_ntp_synced


devices_tests_bp = Blueprint('devices_tests', __name__)


def get_device_manager():
    # Request handlers run with app context; worker threads may not.
    if has_app_context():
        return current_app.extensions['device_manager']
    return DeviceManager()


@devices_tests_bp.route('/api/v1/ports')
@jwt_required()
def list_ports():
    ports = []
    for port in serial.tools.list_ports.comports():
        ports.append({
            'name': port.name,
            'device': port.device,
            'description': port.description
        })
    return jsonify(ports)

@devices_tests_bp.route("/api/v1/devices")
@jwt_required()
def list_devices():
    try:
        devices = db.session.query(Device).all()
        return jsonify([{
            "id": device.id,
            "name": device.name,
            "device_type": device.device_type,
            "serial_port": device.serial_port,
            "mac_address": device.mac_address,
            "logging": device.logging,
            "connected": device.connected
        } for device in devices])
    finally:
        db.session.close()


@devices_tests_bp.route("/api/v1/devices/<int:device_id>", methods=['GET'])
@jwt_required()
def get_device(device_id):
    """Get a specific device by ID"""
    try:
        device = Device.query.get(device_id)
        if not device:
            return jsonify({"error": "Device not found"}), 404
        
        return jsonify({
            "id": device.id,
            "name": device.name,
            "device_type": device.device_type,
            "serial_port": device.serial_port,
            "mac_address": device.mac_address,
            "logging": device.logging,
            "connected": device.connected
        })
    finally:
        db.session.close()


@devices_tests_bp.route("/api/v1/devices/<int:device_id>", methods=['PUT'])
@jwt_required()
@require_role(['admin', 'operator'])
def update_device(device_id):
    """Update device information"""
    try:
        device = Device.query.get(device_id)
        if not device or not device.connected:
            return jsonify({"error": "Device not found or not connected"}), 404
        
        # Get handler
        handler = get_device_manager().get_black_box(device_id)
        if not handler:
            return jsonify({"error": "Device handler not found"}), 404
        
        data = request.get_json()
        name = data.get('name')
        
        if not name:
            return jsonify({"error": "name is required"}), 400
        
        success = handler.set_name(name)
        
        if success:
            # Update database too
            device.name = name
        
        if 'serial_port' in data:
            # Check if new port is already in use by another device
            if data['serial_port'] != device.serial_port:
                existing = Device.query.filter_by(serial_port=data['serial_port']).first()
                if existing:
                    return jsonify({"error": f"Port {data['serial_port']} already in use by another device"}), 409
            device.serial_port = data['serial_port']
        
        db.session.commit()
        
        return jsonify({
            "id": device.id,
            "name": device.name,
            "device_type": device.device_type,
            "serial_port": device.serial_port,
            "mac_address": device.mac_address,
            "logging": device.logging,
            "connected": device.connected
        })
    except Exception as e:
        db.session.rollback()
        return internal_error(e)
    finally:
        db.session.close()


@devices_tests_bp.route("/api/v1/devices/<int:device_id>", methods=['DELETE'])
@jwt_required()
@require_role(['admin', 'operator'])
def delete_device(device_id):
    """Delete a device (only if not connected)"""
    try:
        device = Device.query.get(device_id)
        if not device:
            return jsonify({"error": "Device not found"}), 404
        
        if device.connected:
            return jsonify({"error": "Cannot delete connected device. Disconnect first."}), 400
        
        db.session.delete(device)
        db.session.commit()
        
        return jsonify({"message": "Device deleted successfully"}), 200
    except Exception as e:
        db.session.rollback()
        return internal_error(e)
    finally:
        db.session.close()


@devices_tests_bp.route("/api/v1/devices/by_mac/<mac_address>")
@jwt_required()
def find_device_by_mac(mac_address):
    """Find a device by MAC address"""
    try:
        device = Device.query.filter_by(mac_address=mac_address).first()
        if not device:
            return jsonify({"error": "Device not found"}), 404
        
        return jsonify({
            "id": device.id,
            "name": device.name,
            "device_type": device.device_type,
            "serial_port": device.serial_port,
            "mac_address": device.mac_address,
            "logging": device.logging,
            "connected": device.connected
        })
    finally:
        db.session.close()


@devices_tests_bp.route("/api/v1/devices/discover")
@jwt_required()
@require_role(['admin', 'operator'])
def discover_devices():
    """Discover and register all valid devices (blackbox or chimera) on available serial ports"""
    import concurrent.futures
    import threading
    
    valid_devices = []
    lock = threading.Lock()
    # Resolve manager once in request context; worker threads must not touch current_app.
    manager = get_device_manager()
    
    def check_port(port_info):
        """Check a single port for valid device"""
        # Skip Bluetooth ports to avoid blocking issues
        if 'Bluetooth' in port_info.device or 'Bluetooth' in port_info.description:
            return
        
        try:
            # Connect to the device
            connected = manager.connect(port_info.device)
            
            if not connected:
                return
            
            device = manager.get_device_by_port(port_info.device)
            if device.device_type in ['black-box', 'chimera']:
                with lock:
                    valid_devices.append({
                        "id": device.id, 
                        "name": device.device_name,
                        "port": port_info.device,
                        "device_type": device.device_type,
                        "logging": device.is_logging
                    })
        except Exception as e:
            print(str(e))
            pass
    
    # Get all available serial ports
    ports = list(serial.tools.list_ports.comports())

    
    # Check all ports in parallel with a thread pool
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(ports))) as executor:
        executor.map(check_port, ports)
    
    return jsonify(valid_devices)

@devices_tests_bp.route("/api/v1/devices/connect", methods=['POST'])
@jwt_required()
@require_role(['admin', 'operator'])
def connect_device():
    """Connect to a device and auto-register if needed"""
    try:
        data = request.get_json()
        serial_port = data.get('serial_port')
        device_name = data.get('device_name')
        
        if not serial_port:
            return jsonify({"error": "serial_port is required"}), 400
        
        # Use device manager to connect (auto-registers if needed)
        result = get_device_manager().connect(serial_port, device_name)
        
        if result:
            return jsonify(result), 200
        else:
            return jsonify(result), 400
    except Exception as e:
        return internal_error(e)

@devices_tests_bp.route("/api/v1/devices/disconnect/<string:port>", methods=['POST'])
@jwt_required()
@require_role(['admin', 'operator'])
def disconnect_device_by_port(port):
    """Disconnect a device by port"""
    try:
        success = get_device_manager().disconnect_by_port(port)
        
        if success:
            return jsonify({"message": "Device disconnected successfully"}), 200
        else:
            return jsonify({"error": "Device not found or not connected"}), 404
    except Exception as e:
        return internal_error(e)

@devices_tests_bp.route("/api/v1/devices/<int:device_id>/disconnect", methods=['POST'])
@jwt_required()
@require_role(['admin', 'operator'])
def disconnect_device(device_id):
    """Disconnect a device by ID"""
    try:
        success = get_device_manager().disconnect_device(device_id)
        
        if success:
            return jsonify({"message": "Device disconnected successfully"}), 200
        else:
            return jsonify({"error": "Device not found or not connected"}), 404
    except Exception as e:
        return internal_error(e)

@devices_tests_bp.route("/api/v1/devices/connected")
@jwt_required()
def list_connected_devices():
    """List all currently connected devices with availability status"""
    try:
        # Return connected devices, deduplicated by port
        # If multiple records share a port, prefer the one with an active handler
        manager = get_device_manager()
        all_connected = Device.query.filter_by(connected=True).all()
        seen_ports = {}
        for d in all_connected:
            port = d.serial_port
            if port not in seen_ports:
                seen_ports[port] = d
            elif d.id in manager._active_handlers:
                seen_ports[port] = d
        connected_devices = list(seen_ports.values())

        devices_list = []
        for device in connected_devices:
            device_data = {
                "id": device.id,
                "name": device.name,
                "device_type": device.device_type,
                "serial_port": device.serial_port,
                "mac_address": device.mac_address,
                "connected": device.connected,
                "logging": device.logging,
                "active_test_id": device.active_test_id,
                "active_test_name": None
            }

            # Get test name if device is in an active test
            if device.active_test_id:
                from database.models import Test
                test = Test.query.get(device.active_test_id)
                if test:
                    device_data["active_test_name"] = test.name

            devices_list.append(device_data)

        return jsonify(devices_list)
    except Exception as e:
        return internal_error(e)

@devices_tests_bp.route("/api/v1/devices/discover", methods=['POST'])
@jwt_required()
@require_role(['admin', 'operator'])
def discover_device():
    """Discover device information without registering it"""
    try:
        data = request.get_json()
        
        if not data.get('serial_port'):
            return jsonify({"error": "serial_port is required"}), 400
        if not data.get('device_type'):
            return jsonify({"error": "device_type is required"}), 400
        
        device_info = {"error": "Device type not supported"}
        temp_handler = None
        
        try:
            if data.get('device_type') == 'black-box':
                from black_box_handler import BlackBoxHandler
                temp_handler = BlackBoxHandler(data.get('serial_port'))
                temp_handler.connect()
                device_info = {
                    "device_type": "blackbox",
                    "port": data.get('serial_port'),
                    "device_name": temp_handler.device_name,
                    "mac_address": temp_handler.mac_address,
                    "is_logging": temp_handler.is_logging,
                    "current_log_file": temp_handler.current_log_file
                }
            elif data.get('device_type') == 'chimera':
                from chimera_handler import ChimeraHandler
                temp_handler = ChimeraHandler(data.get('serial_port'))
                temp_handler.connect()
                device_info = {
                    "device_type": "chimera",
                    "port": temp_handler.port,
                    "device_name": temp_handler.device_name,
                    "mac_address": temp_handler.mac_address,
                    "is_logging": temp_handler.is_logging,
                    "current_channel": temp_handler.current_channel,
                    "seconds_elapsed": temp_handler.seconds_elapsed
                }
            
            if temp_handler:
                temp_handler.disconnect()
        except Exception as e:
            if temp_handler:
                temp_handler.disconnect()
            return jsonify({"error": f"Failed to discover device: {str(e)}"}), 500
        
        return jsonify(device_info)
    except Exception as e:
        return internal_error(e)


# Sample Management Endpoints
MAX_SAMPLE_IMAGE_BYTES = 2 * 1024 * 1024
ALLOWED_SAMPLE_IMAGE_MIME_TYPES = {
    'image/jpeg',
    'image/png',
    'image/webp',
    'image/gif',
}


def _parse_bool(value):
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {'1', 'true', 'yes', 'on'}


def _parse_optional_float(value):
    if value is None or value == '':
        return None
    return float(value)


def _parse_sample_request_data():
    content_type = request.content_type or ''
    if content_type.startswith('multipart/form-data'):
        return request.form.to_dict()
    return request.get_json(silent=True) or {}


def _extract_sample_image():
    uploaded_image = request.files.get('image')
    if not uploaded_image or not uploaded_image.filename:
        return None, None, None, None

    if uploaded_image.mimetype not in ALLOWED_SAMPLE_IMAGE_MIME_TYPES:
        return None, None, None, "Unsupported image format. Use JPG, PNG, WEBP, or GIF."

    image_data = uploaded_image.read()
    if not image_data:
        return None, None, None, "Uploaded image is empty."

    if len(image_data) > MAX_SAMPLE_IMAGE_BYTES:
        return None, None, None, "Image exceeds 2 MB size limit."

    safe_filename = secure_filename(uploaded_image.filename)[:255]
    return image_data, uploaded_image.mimetype, safe_filename or None, None


def _sample_to_dict(sample):
    return {
        "id": sample.id,
        "sample_name": sample.sample_name,
        "substrate_source": sample.substrate_source,
        "description": sample.description,
        "substrate_type": sample.substrate_type,
        "substrate_subtype": sample.substrate_subtype,
        "ash_content": sample.ash_content,
        "c_content": sample.c_content,
        "n_content": sample.n_content,
        "substrate_percent_ts": sample.substrate_percent_ts,
        "substrate_percent_vs": sample.substrate_percent_vs,
        "author": sample.author,
        "date_created": sample.date_created.isoformat() + "Z" if sample.date_created else None,
        "is_inoculum": sample.is_inoculum,
        "has_image": bool(sample.sample_image_data),
        "sample_image_url": f"/api/v1/samples/{sample.id}/image" if sample.sample_image_data else None
    }


@devices_tests_bp.route("/api/v1/samples", methods=['POST'])
@jwt_required()
@require_role(['admin', 'operator'])
def create_sample():
    """Create a new sample"""
    try:
        from datetime import datetime
        data = _parse_sample_request_data()
        if not data.get('sample_name'):
            return jsonify({"error": "sample_name is required"}), 400
        if not data.get('substrate_source'):
            return jsonify({"error": "substrate_source is required"}), 400

        image_data, image_mime_type, image_filename, image_error = _extract_sample_image()
        if image_error:
            return jsonify({"error": image_error}), 400

        # Get current user from JWT token
        user_id = get_jwt_identity()
        user = User.query.get(int(user_id))
        author = user.username if user else None

        # Create sample record
        sample = Sample(
            sample_name=data.get('sample_name'),
            substrate_source=data.get('substrate_source'),
            description=data.get('description'),
            substrate_type=data.get('substrate_type'),
            substrate_subtype=data.get('substrate_subtype'),
            ash_content=_parse_optional_float(data.get('ash_content')),
            c_content=_parse_optional_float(data.get('c_content')),
            n_content=_parse_optional_float(data.get('n_content')),
            substrate_percent_ts=_parse_optional_float(data.get('substrate_percent_ts')),
            substrate_percent_vs=_parse_optional_float(data.get('substrate_percent_vs')),
            author=author,
            is_inoculum=_parse_bool(data.get('is_inoculum', False)),
            sample_image_data=image_data,
            sample_image_mime_type=image_mime_type,
            sample_image_filename=image_filename,
            date_created=datetime.utcnow()
        )

        db.session.add(sample)
        db.session.commit()

        return jsonify({
            "success": True,
            "sample_id": sample.id,
            "message": "Sample created successfully"
        }), 201

    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 400

@devices_tests_bp.route("/api/v1/samples", methods=['GET'])
@jwt_required()
def list_substrate_samples():
    """Get samples (substrates by default). Use include_inoculum=true to include inoculums."""
    try:
        include_inoculum = request.args.get('include_inoculum') == 'true'
        query = Sample.query
        if not include_inoculum:
            query = query.filter_by(is_inoculum=False)
        samples = query.all()
        return jsonify([_sample_to_dict(sample) for sample in samples])
    except Exception as e:
        db.session.rollback()
        print(f"Error fetching samples: {e}")
        return internal_error(e)

@devices_tests_bp.route("/api/v1/inoculum", methods=['GET'])
@jwt_required()
def list_inoculum_samples():
    """Get all inoculum samples"""
    try:
        # Only return inoculum samples for inoculum selection
        inoculums = Sample.query.filter_by(is_inoculum=True).all()
        return jsonify([{
            "id": sample.id,
            "inoculum_source": sample.substrate_source,  # Display as inoculum_source for compatibility
            "sample_name": sample.sample_name,
            "description": sample.description,
            "date_created": sample.date_created.isoformat() + "Z" if sample.date_created else None,
            "has_image": bool(sample.sample_image_data),
            "sample_image_url": f"/api/v1/samples/{sample.id}/image" if sample.sample_image_data else None
        } for sample in inoculums])
    except Exception as e:
        db.session.rollback()
        print(f"Error fetching inoculums: {e}")
        return internal_error(e)


@devices_tests_bp.route("/api/v1/samples/<int:sample_id>/image", methods=['GET'])
@jwt_required()
def get_sample_image(sample_id):
    """Download a sample image."""
    try:
        sample = Sample.query.get(sample_id)
        if not sample:
            return jsonify({"error": "Sample not found"}), 404
        if not sample.sample_image_data:
            return jsonify({"error": "Sample image not found"}), 404

        response = send_file(
            io.BytesIO(sample.sample_image_data),
            mimetype=sample.sample_image_mime_type or 'application/octet-stream',
            as_attachment=False,
            download_name=sample.sample_image_filename or f"sample-{sample_id}.bin"
        )
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
        return response
    except Exception as e:
        return internal_error(e)


@devices_tests_bp.route("/api/v1/samples/<int:sample_id>", methods=['PUT'])
@jwt_required()
@require_role(['admin', 'operator'])
def update_sample(sample_id):
    """Update an existing sample"""
    try:
        sample = Sample.query.get(sample_id)
        if not sample:
            return jsonify({"error": "Sample not found"}), 404

        data = _parse_sample_request_data()
        if data is None:
            return jsonify({"error": "Invalid request payload"}), 400

        image_data, image_mime_type, image_filename, image_error = _extract_sample_image()
        if image_error:
            return jsonify({"error": image_error}), 400
        clear_image = _parse_bool(data.get('clear_image')) if 'clear_image' in data else False
        
        # Update fields
        if 'sample_name' in data:
            sample.sample_name = data['sample_name']
        if 'substrate_source' in data:
            sample.substrate_source = data['substrate_source']
        if 'description' in data:
            sample.description = data['description']
        if 'substrate_type' in data:
            sample.substrate_type = data['substrate_type']
        if 'substrate_subtype' in data:
            sample.substrate_subtype = data['substrate_subtype']
        if 'ash_content' in data:
            sample.ash_content = _parse_optional_float(data['ash_content'])
        if 'c_content' in data:
            sample.c_content = _parse_optional_float(data['c_content'])
        if 'n_content' in data:
            sample.n_content = _parse_optional_float(data['n_content'])
        if 'substrate_percent_ts' in data:
            sample.substrate_percent_ts = _parse_optional_float(data['substrate_percent_ts'])
        if 'substrate_percent_vs' in data:
            sample.substrate_percent_vs = _parse_optional_float(data['substrate_percent_vs'])
        if 'author' in data:
            sample.author = data['author']
        if 'is_inoculum' in data:
            sample.is_inoculum = _parse_bool(data['is_inoculum'])

        if image_data is not None:
            sample.sample_image_data = image_data
            sample.sample_image_mime_type = image_mime_type
            sample.sample_image_filename = image_filename
        elif clear_image:
            sample.sample_image_data = None
            sample.sample_image_mime_type = None
            sample.sample_image_filename = None

        if 'other' in data:
            sample.other = data['other']
        if 'reactor' in data:
            sample.reactor = data['reactor']
        if 'temperature' in data:
            sample.temperature = float(data['temperature']) if data['temperature'] else None

        db.session.commit()

        # Audit log entry
        try:
            user_id = get_jwt_identity()
            log_audit(
                int(user_id),
                'update_sample',
                'sample',
                sample_id,
                f"Updated sample '{sample.sample_name}'"
            )
        except Exception as audit_error:
            print(f"[AUDIT] Failed to log sample update: {audit_error}")

        return jsonify({
            "success": True,
            "message": "Sample updated successfully"
        }), 200

    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 400

@devices_tests_bp.route("/api/v1/samples/<int:sample_id>", methods=['DELETE'])
@jwt_required()
@require_role(['admin', 'operator'])
def delete_sample(sample_id):
    """Delete a sample"""
    try:
        sample = Sample.query.get(sample_id)
        if not sample:
            return jsonify({"error": "Sample not found"}), 404

        db.session.delete(sample)
        db.session.commit()

        return jsonify({
            "success": True,
            "message": "Sample deleted successfully"
        }), 200

    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 400


# Test Management Endpoints
@devices_tests_bp.route("/api/v1/tests", methods=['POST'])
@jwt_required()
@require_role(['admin', 'operator'])
def create_test():
    """Create a new test"""
    try:
        from datetime import datetime
        data = request.get_json()

        if not data.get('name'):
            return jsonify({"error": "Test name is required"}), 400

        # Get current user from JWT token
        user_id = get_jwt_identity()
        user = User.query.get(int(user_id))
        created_by = user.username if user else None

        test = Test(
            name=data.get('name'),
            description=data.get('description'),
            created_by=created_by,
            date_created=datetime.utcnow(),
            status='setup'
        )
        
        db.session.add(test)
        db.session.commit()
        
        return jsonify({
            "success": True,
            "test_id": test.id,
            "message": "Test created successfully"
        }), 201
        
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 400

@devices_tests_bp.route("/api/v1/tests", methods=['GET'])
@jwt_required()
def list_tests():
    """Get all tests"""
    try:
        status = request.args.get('status')
        include_devices = request.args.get('include_devices') == 'true'
        
        query = Test.query
        if status:
            query = query.filter_by(status=status)
            
        tests = query.all()
        
        results = []
        for test in tests:
            test_data = {
                "id": test.id,
                "name": test.name,
                "description": test.description,
                "created_by": test.created_by,
                "date_created": test.date_created.isoformat() + "Z" if test.date_created else None,
                "date_started": test.date_started.isoformat() + "Z" if test.date_started else None,
                "date_ended": test.date_ended.isoformat() + "Z" if test.date_ended else None,
                "status": test.status
            }
            
            if include_devices:
                # Get devices from active assignment OR configuration
                # 1. Active devices
                device_ids = set([d.id for d in Device.query.filter_by(active_test_id=test.id).all()])
                
                # 2. Configured devices (for completed tests)
                configs = ChannelConfiguration.query.filter_by(test_id=test.id).all()
                for c in configs:
                    device_ids.add(c.device_id)
                    
                chimera_configs = ChimeraConfiguration.query.filter_by(test_id=test.id).all()
                for c in chimera_configs:
                    device_ids.add(c.device_id)
                
                # Fetch device details
                if device_ids:
                    devices = Device.query.filter(Device.id.in_(list(device_ids))).all()
                    test_data['devices'] = [{
                        "id": d.id,
                        "name": d.name,
                        "device_type": d.device_type,
                        "serial_port": d.serial_port,
                        "logging": d.logging
                    } for d in devices]
                else:
                    test_data['devices'] = []
                
            results.append(test_data)
            
        return jsonify(results)
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@devices_tests_bp.route("/api/v1/tests/<int:test_id>", methods=['GET'])
@jwt_required()
def get_test(test_id):
    """Get a specific test with its channel configurations"""
    try:
        test = Test.query.get(test_id)
        if not test:
            return jsonify({"error": "Test not found"}), 404

        # Get channel configurations for this test
        configurations = ChannelConfiguration.query.filter_by(test_id=test_id).all()

        return jsonify({
            "id": test.id,
            "name": test.name,
            "description": test.description,
            "created_by": test.created_by,
            "date_created": test.date_created.isoformat() + "Z" if test.date_created else None,
            "date_started": test.date_started.isoformat() + "Z" if test.date_started else None,
            "date_ended": test.date_ended.isoformat() + "Z" if test.date_ended else None,
            "status": test.status,
            "configurations": [{
                "id": config.id,
                "device_id": config.device_id,
                "channel_number": config.channel_number,
                "inoculum_sample_id": config.inoculum_sample_id,
                "inoculum_weight_grams": config.inoculum_weight_grams,
                "substrate_sample_id": config.substrate_sample_id,
                "substrate_weight_grams": config.substrate_weight_grams,
                "tumbler_volume": config.tumbler_volume,
                "chimera_channel": config.chimera_channel,
                "in_service": config.in_service if config.in_service is not None else True,
                "notes": config.notes
            } for config in configurations]
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@devices_tests_bp.route("/api/v1/tests/<int:test_id>", methods=['PUT'])
@jwt_required()
@require_role(['admin', 'operator'])
def update_test(test_id):
    """Update test name/description"""
    try:
        data = request.get_json() or {}
        test = Test.query.get(test_id)
        if not test:
            return jsonify({"error": "Test not found"}), 404

        name = data.get('name')
        description = data.get('description')

        if name is not None:
            if not str(name).strip():
                return jsonify({"error": "Test name cannot be empty"}), 400
            test.name = name
        if description is not None:
            test.description = description

        db.session.commit()

        user_id = get_jwt_identity()
        user = User.query.get(int(user_id))
        audit_log = AuditLog(
            user_id=int(user_id),
            action='update_test',
            target_type='test',
            target_id=test_id,
            details=f"Updated test '{test.name}' by {user.username if user else 'Unknown'}"
        )
        db.session.add(audit_log)
        db.session.commit()

        return jsonify({
            "success": True,
            "test": {
                "id": test.id,
                "name": test.name,
                "description": test.description
            }
        }), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 400

@devices_tests_bp.route("/api/v1/tests/<int:test_id>/chimera-configuration", methods=['GET'])
@jwt_required()
def get_chimera_configuration(test_id):
    """Get comprehensive test configuration including Chimera timing and channel details"""
    try:
        test = Test.query.get(test_id)
        if not test:
            return jsonify({"error": "Test not found"}), 404

        # Get Chimera configuration for this test
        chimera_config = ChimeraConfiguration.query.filter_by(test_id=test_id).first()

        if not chimera_config:
            return jsonify({
                "test_id": test_id,
                "test_name": test.name,
                "test_status": test.status,
                "chimera_config": None,
                "channels": []
            }), 200

        # Build Chimera config response
        chimera_config_data = {
            "id": chimera_config.id,
            "flush_time_seconds": chimera_config.flush_time_seconds,
            "recirculation_mode": chimera_config.recirculation_mode,
            "recirculation_delay_seconds": chimera_config.recirculation_delay_seconds,
            "recirculation_duration_seconds": chimera_config.recirculation_duration_seconds,
            "service_sequence": chimera_config.service_sequence,
            "ec_service_sequence": chimera_config.ec_service_sequence
        }

        # Get all channel configurations for this Chimera config
        channel_configs = ChimeraChannelConfiguration.query.filter_by(
            chimera_config_id=chimera_config.id
        ).all()

        channels = []
        for channel_cfg in channel_configs:
            # Get sample information linked to this channel
            sample_name = None
            inoculum_name = None
            substrate_name = None
            inoculum_sample_id = None
            substrate_sample_id = None

            # Find BlackBox configuration for this Chimera channel
            bb_config = ChannelConfiguration.query.filter_by(
                test_id=test_id,
                chimera_channel=channel_cfg.channel_number
            ).first()

            if bb_config:
                if bb_config.inoculum_sample_id:
                    inoculum_sample_id = bb_config.inoculum_sample_id
                    inoculum = Sample.query.get(bb_config.inoculum_sample_id)
                    inoculum_name = inoculum.sample_name if inoculum else "Unknown Inoculum"

                if bb_config.substrate_sample_id:
                    substrate_sample_id = bb_config.substrate_sample_id
                    substrate = Sample.query.get(bb_config.substrate_sample_id)
                    substrate_name = substrate.sample_name if substrate else "Unknown Substrate"

                if inoculum_name and substrate_name:
                    sample_name = f"{inoculum_name} + {substrate_name}"
                elif inoculum_name:
                    sample_name = inoculum_name
                elif substrate_name:
                    sample_name = substrate_name

            channels.append({
                "channel_number": channel_cfg.channel_number,
                "open_time_seconds": channel_cfg.open_time_seconds,
                "volume_threshold_ml": channel_cfg.volume_threshold_ml,
                "sample_name": sample_name,
                "inoculum_sample_id": inoculum_sample_id,
                "inoculum_name": inoculum_name,
                "substrate_sample_id": substrate_sample_id,
                "substrate_name": substrate_name
            })

        # Sort channels by channel number
        channels.sort(key=lambda x: x['channel_number'])

        return jsonify({
            "test_id": test_id,
            "test_name": test.name,
            "test_status": test.status,
            "chimera_config": chimera_config_data,
            "channels": channels
        }), 200

    except Exception as e:
        return internal_error(e)

@devices_tests_bp.route("/api/v1/tests/<int:test_id>/blackbox-configuration/<int:device_id>", methods=['GET'])
@jwt_required()
def get_blackbox_configuration(test_id, device_id):
    """Get BlackBox channel-to-sample mapping for a specific device in a test"""
    try:
        test = Test.query.get(test_id)
        if not test:
            return jsonify({"error": "Test not found"}), 404

        device = Device.query.get(device_id)
        if not device:
            return jsonify({"error": "Device not found"}), 404

        # Get all channel configurations for this test and device
        channel_configs = ChannelConfiguration.query.filter_by(
            test_id=test_id,
            device_id=device_id
        ).all()

        channels = []
        for channel_cfg in channel_configs:
            inoculum_name = None
            substrate_name = None

            if channel_cfg.inoculum_sample_id:
                inoculum = Sample.query.get(channel_cfg.inoculum_sample_id)
                inoculum_name = inoculum.sample_name if inoculum else "Unknown Inoculum"

            if channel_cfg.substrate_sample_id:
                substrate = Sample.query.get(channel_cfg.substrate_sample_id)
                substrate_name = substrate.sample_name if substrate else "Unknown Substrate"

            # Determine sample name display
            if inoculum_name and substrate_name:
                sample_name = f"{inoculum_name} + {substrate_name}"
            elif inoculum_name:
                sample_name = inoculum_name
            elif substrate_name:
                sample_name = substrate_name
            else:
                sample_name = None

            channels.append({
                "channel_number": channel_cfg.channel_number,
                "sample_name": sample_name,
                "inoculum_sample_id": channel_cfg.inoculum_sample_id,
                "inoculum_name": inoculum_name,
                "substrate_sample_id": channel_cfg.substrate_sample_id,
                "substrate_name": substrate_name,
                "inoculum_weight_grams": channel_cfg.inoculum_weight_grams,
                "substrate_weight_grams": channel_cfg.substrate_weight_grams,
                "tumbler_volume": channel_cfg.tumbler_volume,
                "chimera_channel": channel_cfg.chimera_channel,
                "in_service": channel_cfg.in_service if channel_cfg.in_service is not None else True
            })

        # Sort channels by channel number
        channels.sort(key=lambda x: x['channel_number'])

        return jsonify({
            "test_id": test_id,
            "device_id": device_id,
            "device_name": device.name,
            "test_name": test.name,
            "channels": channels
        }), 200

    except Exception as e:
        return internal_error(e)

def configure_ec_sensors(chimera_handler, chimera_config):
    """Apply a test's electrochemical sensor selection before it starts.

    The third manifold is switched to match: on when any sensor is selected,
    off when none is (the firmware then reads no electrochemical sensors, and
    would divide by zero with it on). Returns an error message, or None if the
    test can go ahead.
    """
    manifold_enabled = chimera_handler.get_ec_manifold()
    sequence = chimera_config.ec_service_sequence

    if manifold_enabled is None:
        # Firmware without the third manifold reads every sensor
        return "the Chimera's firmware does not support selecting them" if sequence else None

    if sequence is None:
        # Nothing was selected for this test, so it runs with what the device
        # has stored. Record that with the test.
        sequence = '0000'
        if manifold_enabled:
            success, sequence, message = chimera_handler.get_ec_service()
            if not success:
                return message
        chimera_config.ec_service_sequence = sequence

    if '1' in sequence:
        success, message = chimera_handler.set_ec_service(sequence)
        if not success:
            return message

    success, message = chimera_handler.set_ec_manifold('1' in sequence)
    return None if success else message


@devices_tests_bp.route("/api/v1/tests/<int:test_id>/start", methods=['POST'])
@jwt_required()
@require_role(['admin', 'operator', 'technician'])
def start_test(test_id):
    """Start a test and assign it to devices, initiating logging"""
    started_devices = []
    try:
        from datetime import datetime
        test = Test.query.get(test_id)
        if not test:
            return jsonify({"error": "Test not found"}), 404

        if test.status != 'setup':
            return jsonify({"error": "Test must be in setup status to start"}), 400

        # Get device_ids from request body (explicitly selected devices)
        request_data = request.get_json() or {}
        device_ids = request_data.get('device_ids', [])

        # If no explicit device selection, fallback to devices in configurations
        if not device_ids:
            configurations = ChannelConfiguration.query.filter_by(test_id=test_id).all()
            device_ids = list(set([config.device_id for config in configurations]))

        # Get all configurations for channel setup (still needed for BlackBox config)
        configurations = ChannelConfiguration.query.filter_by(test_id=test_id).all()

        # Only configure Chimera devices that are explicitly selected in device_ids
        # Find Chimera devices in the selected device_ids
        chimera_devices = Device.query.filter(
            Device.id.in_(device_ids),
            Device.device_type.in_(['chimera', 'chimera-max'])
        ).all()

        for chimera_device in chimera_devices:
            # Check ChimeraConfiguration for settings
            chimera_config = ChimeraConfiguration.query.filter_by(
                test_id=test_id,
                device_id=chimera_device.id
            ).first()

            chimera_handler = get_device_manager().get_device(chimera_device.id)
            if chimera_handler and chimera_config:
                # 1. Set flush time (convert seconds to milliseconds)
                # First get current timing to preserve channel times
                success, current_timing, _ = chimera_handler.get_timing()
                channel_times = current_timing.get('channel_times_ms', [600000] * 15) if success else [600000] * 15
                current_open_time_ms = channel_times[0] if channel_times else 600000
                flush_time_ms = int(chimera_config.flush_time_seconds * 1000)
                success, msg = chimera_handler.set_all_timing(current_open_time_ms, flush_time_ms)
                if not success:
                    return jsonify({"error": f"Failed to configure Chimera timing on {chimera_device.name}: {msg}"}), 500

                # 2. Set service sequence (which channels are in service)
                success, msg = chimera_handler.set_service(chimera_config.service_sequence)
                if not success:
                    return jsonify({"error": f"Failed to configure Chimera service sequence on {chimera_device.name}: {msg}"}), 500

                # 3. Set per-channel timing for all in-service channels
                channel_configs = ChimeraChannelConfiguration.query.filter_by(
                    chimera_config_id=chimera_config.id
                ).all()
                for channel_cfg in channel_configs:
                    chimera_handler.set_channel_timing(
                        channel_cfg.channel_number,
                        channel_cfg.open_time_seconds
                    )

                # 4. Set recirculation mode
                # Recirculation is only available for chimera-max devices (check global config)
                # Standard chimera devices must have recirculation disabled
                mode_map = {'off': 0, 'periodic': 1, 'volume': 2}
                device_model = current_app.config.get('CHIMERA_DEVICE_MODEL', 'chimera')

                if device_model == 'chimera-max':
                    # chimera-max can use configured recirculation settings
                    chimera_mode = mode_map.get(chimera_config.recirculation_mode, 0)

                    # Electrochemical sensors are only read while recirculating
                    if chimera_mode != 0:
                        error = configure_ec_sensors(chimera_handler, chimera_config)
                        if error:
                            return jsonify({"error": f"Failed to configure electrochemical sensors on {chimera_device.name}: {error}"}), 500

                    chimera_handler.set_recirculate(chimera_mode)

                    # If periodic mode, also set the delay and run duration
                    if chimera_config.recirculation_mode == 'periodic':
                        if chimera_config.recirculation_delay_seconds:
                            chimera_handler.set_recirculation_delay(chimera_config.recirculation_delay_seconds)
                        if chimera_config.recirculation_duration_seconds:
                            chimera_handler.set_recirculation_duration(chimera_config.recirculation_duration_seconds)
                else:
                    # Standard chimera devices must have recirculation disabled
                    chimera_handler.set_recirculate(0)

        # Use exactly the device_ids that were explicitly selected by the user
        all_device_ids = device_ids

        # Check all devices are connected
        for device_id in all_device_ids:
            device = Device.query.get(device_id)
            if not device:
                return jsonify({"error": f"Device {device_id} not found"}), 404
            if not device.connected:
                return jsonify({"error": f"Device {device.name} is not connected"}), 400
            if device.active_test_id and device.active_test_id != test_id:
                return jsonify({"error": f"Device {device.name} is already in use by another test"}), 400

        # Ensure at least one in-service channel for each selected BlackBox device
        def is_blackbox_device_type(device_type):
            if not device_type:
                return False
            normalized = str(device_type).lower().replace('_', '-').replace(' ', '-')
            return normalized in ['black-box', 'blackbox']

        blackbox_devices = []
        for device_id in all_device_ids:
            device = Device.query.get(device_id)
            if device and is_blackbox_device_type(device.device_type):
                blackbox_devices.append(device)
        for device in blackbox_devices:
            has_in_service = ChannelConfiguration.query.filter(
                ChannelConfiguration.test_id == test_id,
                ChannelConfiguration.device_id == device.id,
                or_(ChannelConfiguration.in_service == True, ChannelConfiguration.in_service.is_(None))
            ).first()
            if not has_in_service:
                return jsonify({"error": f"No in-service channels configured for {device.name}. Please enable at least one channel."}), 400

        # Update test status
        test.status = 'running'
        test.date_started = datetime.utcnow()

        # Start logging on each device
        logging_results = []
        for device_id in all_device_ids:
            device = Device.query.get(device_id)
            handler = get_device_manager().get_device(device_id)

            if not handler:
                for started_device, started_handler in started_devices:
                    try:
                        if started_handler:
                            started_handler.stop_logging()
                    except Exception:
                        pass
                    if started_handler:
                        try:
                            started_handler.set_test_id(None)
                        except Exception:
                            pass
                db.session.rollback()
                return jsonify({"error": f"Handler not found for device {device.name}. Any devices already started were stopped."}), 500

            # Start logging based on device type
            if device.device_type in ['black-box', 'black_box']:
                # Generate filename - keep it very short for BlackBox firmware compatibility
                # Device firmware has 20-char limit to avoid buffer overflow
                import re

                # Clean test name: only letters, numbers, and underscores
                clean_test_name = re.sub(r'[^a-zA-Z0-9_]', '', test.name.replace(' ', '_'))[:8]
                # Clean device name
                clean_device_name = re.sub(r'[^a-zA-Z0-9_]', '', device.name.replace(' ', '_'))[:5]
                # Short timestamp
                timestamp = datetime.now().strftime('%m%d%H%M')  # MMDDHHMM (8 chars)

                # Format: testname_dev_timestamp (max 8+1+5+1+8 = 23 chars before truncation)
                filename = f"{clean_test_name}_{clean_device_name}_{timestamp}"

                # Final safety: truncate to 20 chars max (firmware buffer limit)
                if len(filename) > 20:
                    filename = filename[:20]

                print(f"[DEBUG] Generated filename: '{filename}' (length: {len(filename)})")
                success, message = handler.start_logging(filename)
                if not success:
                    for started_device, started_handler in started_devices:
                        try:
                            if started_handler:
                                started_handler.stop_logging()
                        except Exception:
                            pass
                        if started_handler:
                            try:
                                started_handler.set_test_id(None)
                            except Exception:
                                pass
                    db.session.rollback()
                    return jsonify({"error": f"Failed to start logging on {device.name}: {message}. Any devices already started were stopped."}), 500

                logging_results.append({
                    "device": device.name,
                    "filename": filename,
                    "message": message
                })

            elif device.device_type in ['chimera', 'chimera-max']:
                print(f"[DEBUG] Starting Chimera logging for device {device.name} (ID: {device.id})")

                # Generate filename - Chimera supports up to 59 characters
                import re

                # Clean test name: only letters, numbers, and underscores
                clean_test_name = re.sub(r'[^a-zA-Z0-9_]', '', test.name.replace(' ', '_'))
                # Clean device name
                clean_device_name = re.sub(r'[^a-zA-Z0-9_]', '', device.name.replace(' ', '_'))

                # Format: testname_devicename_testid (max 59 chars)
                filename = f"{clean_test_name}_{clean_device_name}_t{test_id}"

                # Truncate to 59 chars max (Chimera firmware limit)
                if len(filename) > 59:
                    filename = filename[:59]

                print(f"[DEBUG] Generated Chimera filename: '{filename}' (length: {len(filename)})")
                    
                success, message = handler.start_logging(filename)
                print(f"[DEBUG] Chimera start_logging result: success={success}, message={message}")

                if not success:
                    for started_device, started_handler in started_devices:
                        try:
                            if started_handler:
                                started_handler.stop_logging()
                        except Exception:
                            pass
                        if started_handler:
                            try:
                                started_handler.set_test_id(None)
                            except Exception:
                                pass
                    db.session.rollback()
                    return jsonify({"error": f"Failed to start logging on {device.name}: {message}. Any devices already started were stopped."}), 500

                logging_results.append({
                    "device": device.name,
                    "message": message
                })

            # Set test ID on handler and update device
            handler.set_test_id(test_id)
            device.active_test_id = test_id
            device.logging = True
            started_devices.append((device, handler))

        # test.date_started above was stamped with the Pi's own clock. If
        # that clock wasn't actually NTP-synced (link-up alone doesn't mean
        # NTP succeeded -- see utils/system_time.py), it may be stale, so
        # prefer the authoritative time one of the just-started devices read
        # back from its own battery-backed RTC instead (each handler's
        # start_logging() already made that same choice for itself).
        if not is_ntp_synced():
            for _, started_handler in started_devices:
                device_start_time = getattr(started_handler, 'last_logging_start_time', None)
                if device_start_time:
                    test.date_started = device_start_time
                    break

        db.session.commit()

        # Create audit log entry
        user_id = get_jwt_identity()
        user = User.query.get(int(user_id))
        device_names = [Device.query.get(d_id).name for d_id in all_device_ids]
        audit_log = AuditLog(
            user_id=int(user_id),
            action='start_test',
            target_type='test',
            target_id=test_id,
            details=f"Started test '{test.name}' by {user.username if user else 'Unknown'} with devices: {', '.join(device_names)}"
        )
        db.session.add(audit_log)
        db.session.commit()

        return jsonify({
            "success": True,
            "message": f"Test started with {len(all_device_ids)} devices",
            "logging_results": logging_results
        }), 200

    except Exception as e:
        if started_devices:
            for started_device, started_handler in started_devices:
                if started_handler:
                    # Retry stop_logging to ensure the device actually stops
                    for attempt in range(3):
                        try:
                            success, _ = started_handler.stop_logging()
                            if success:
                                break
                        except Exception:
                            pass
                    try:
                        started_handler.set_test_id(None)
                    except Exception:
                        pass
                # Ensure DB reflects stopped state
                try:
                    started_device.logging = False
                    started_device.active_test_id = None
                except Exception:
                    pass
        db.session.rollback()
        # Commit the logging=False updates since rollback undid them
        if started_devices:
            try:
                for started_device, _ in started_devices:
                    device_fresh = Device.query.get(started_device.id)
                    if device_fresh:
                        device_fresh.logging = False
                        device_fresh.active_test_id = None
                db.session.commit()
            except Exception:
                pass
        return jsonify({"error": str(e)}), 400

@devices_tests_bp.route("/api/v1/tests/<int:test_id>/stop", methods=['POST'])
@jwt_required()
@require_role(['admin', 'operator', 'technician'])
def stop_test(test_id):
    """Stop a test and stop logging on all associated devices"""
    try:
        from datetime import datetime
        test = Test.query.get(test_id)
        if not test:
            return jsonify({"error": "Test not found"}), 404

        # Get all devices involved in this test
        devices = Device.query.filter_by(active_test_id=test_id).all()

        # Stop logging on each device. Keep stopping the test even if one device fails.
        stop_results = []
        for device in devices:
            handler = get_device_manager().get_device(device.id)
            result = None

            try:
                if handler is None:
                    result = {
                        "device": device.name,
                        "success": False,
                        "message": "Device handler unavailable; marked as stopped in database"
                    }
                elif device.device_type == 'plc':
                    # A PLC is not logging rows, it is driving a machine. Stopping
                    # the test closes its configuration timeline and deliberately
                    # leaves the outputs alone - the machine keeps running.
                    from routes.plc import _record_version
                    try:
                        _record_version(test_id, device.id, handler,
                                        "test stopped - machine left running")
                    except Exception:
                        pass
                    result = {
                        "device": device.name,
                        "success": True,
                        "message": "Stopped recording; machine left running"
                    }
                else:
                    # Always issue a stop command for every device in this test.
                    # Relying on cached handler.is_logging can miss devices that are still logging.
                    success, message = handler.stop_logging()
                    result = {
                        "device": device.name,
                        "success": success,
                        "message": message
                    }
            except OSError as e:
                result = {
                    "device": device.name,
                    "success": False,
                    "message": f"Serial I/O error while stopping logging: {e}"
                }
            except Exception as e:
                result = {
                    "device": device.name,
                    "success": False,
                    "message": f"Failed to stop logging: {e}"
                }
            finally:
                # Test is being stopped regardless of serial state.
                device.logging = False
                device.active_test_id = None
                if handler:
                    try:
                        handler.set_test_id(None)
                    except Exception:
                        pass

            stop_results.append(result or {
                "device": device.name,
                "success": False,
                "message": "Unknown stop state"
            })

        # Update test status
        test.status = 'completed'
        test.date_ended = datetime.utcnow()

        db.session.commit()

        # Create audit log entry
        user_id = get_jwt_identity()
        user = User.query.get(int(user_id))
        device_names = [d.name for d in devices]
        audit_log = AuditLog(
            user_id=int(user_id),
            action='stop_test',
            target_type='test',
            target_id=test_id,
            details=f"Stopped test '{test.name}' by {user.username if user else 'Unknown'}" + (f" (devices: {', '.join(device_names)})" if device_names else "")
        )
        db.session.add(audit_log)
        db.session.commit()

        return jsonify({
            "success": True,
            "message": "Test stopped successfully",
            "stop_results": stop_results
        }), 200

    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 400

# Channel Configuration Endpoints
@devices_tests_bp.route("/api/v1/tests/<int:test_id>/configurations", methods=['POST'])
@jwt_required()
@require_role(['admin', 'operator'])
def create_channel_configuration(test_id):
    """Create or update channel configurations for a test"""
    try:
        data = request.get_json()
        configurations = data.get('configurations', [])
        
        if not configurations:
            return jsonify({"error": "No configurations provided"}), 400
        
        def normalize_optional_int(value):
            if value is None:
                return None
            if isinstance(value, str) and value.strip() == '':
                return None
            try:
                return int(value)
            except (TypeError, ValueError):
                return None

        def normalize_float(value, default=0.0):
            if value is None:
                return default
            if isinstance(value, str) and value.strip() == '':
                return default
            try:
                return float(value)
            except (TypeError, ValueError):
                return default

        def normalize_optional_id(value):
            if value is None:
                return None
            if isinstance(value, str) and value.strip() == '':
                return None
            try:
                return int(value)
            except (TypeError, ValueError):
                return None

        def normalize_bool(value, default=True):
            if value is None:
                return default
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)):
                return bool(value)
            if isinstance(value, str):
                lowered = value.strip().lower()
                if lowered in ['true', '1', 'yes', 'y', 'on']:
                    return True
                if lowered in ['false', '0', 'no', 'n', 'off']:
                    return False
            return default

        created_configs = []
        affected_device_ids = set()

        def normalize_device_id(value):
            try:
                return int(value)
            except (TypeError, ValueError):
                return None
        for config_data in configurations:
            device_id = normalize_device_id(config_data.get('device_id'))
            if device_id is None:
                raise ValueError("Invalid device_id in configuration payload")
            inoculum_sample_id = normalize_optional_id(config_data.get('inoculum_sample_id'))
            substrate_sample_id = normalize_optional_id(config_data.get('substrate_sample_id'))
            inoculum_weight_grams = normalize_float(config_data.get('inoculum_weight_grams'), default=0.0)
            substrate_weight_grams = normalize_float(config_data.get('substrate_weight_grams'), default=0.0)
            tumbler_volume = normalize_float(config_data.get('tumbler_volume'), default=0.0)
            chimera_channel = normalize_optional_int(config_data.get('chimera_channel'))
            affected_device_ids.add(device_id)

            # Check if configuration already exists
            existing = ChannelConfiguration.query.filter_by(
                test_id=test_id,
                device_id=device_id,
                channel_number=config_data['channel_number']
            ).first()

            in_service_raw = config_data.get('in_service')
            in_service = normalize_bool(in_service_raw, default=True)
            if in_service_raw is None and existing is not None:
                in_service = existing.in_service

            if existing:
                # Update existing
                existing.inoculum_sample_id = inoculum_sample_id
                existing.inoculum_weight_grams = inoculum_weight_grams
                existing.substrate_sample_id = substrate_sample_id
                existing.substrate_weight_grams = substrate_weight_grams
                existing.tumbler_volume = tumbler_volume
                existing.chimera_channel = chimera_channel
                existing.in_service = in_service
                existing.notes = config_data.get('notes')
                created_configs.append(existing)
            else:
                # Create new
                config = ChannelConfiguration(
                    test_id=test_id,
                    device_id=device_id,
                    channel_number=config_data['channel_number'],
                    inoculum_sample_id=inoculum_sample_id,
                    inoculum_weight_grams=inoculum_weight_grams,
                    substrate_sample_id=substrate_sample_id,
                    substrate_weight_grams=substrate_weight_grams,
                    tumbler_volume=tumbler_volume,
                    chimera_channel=chimera_channel,
                    in_service=in_service,
                    notes=config_data.get('notes')
                )
                db.session.add(config)
                created_configs.append(config)
        
        def is_blackbox_device(device):
            if not device or not device.device_type:
                return False
            normalized = device.device_type.strip().lower().replace('_', '-')
            return normalized in ['black-box', 'blackbox']

        db.session.flush()

        if affected_device_ids:
            from black_box_handler import BlackBoxHandler

            with BlackBoxHandler._db_write_lock:
                blackbox_device_ids = {
                    device.id
                    for device in Device.query.filter(Device.id.in_(affected_device_ids)).all()
                    if is_blackbox_device(device)
                }

                for device_id in blackbox_device_ids:
                    # Clear calculated logs and channel running counters for deterministic rebuild.
                    BlackBoxEventLogData.query.filter_by(test_id=test_id, device_id=device_id).delete(synchronize_session=False)
                    ChannelConfiguration.query.filter_by(
                        test_id=test_id,
                        device_id=device_id
                    ).update({
                        ChannelConfiguration.tip_count: 0,
                        ChannelConfiguration.total_stp_volume: 0.0,
                        ChannelConfiguration.total_net_volume: 0.0,
                        ChannelConfiguration.hourly_tips: 0,
                        ChannelConfiguration.daily_tips: 0,
                        ChannelConfiguration.last_tip_time: None,
                        ChannelConfiguration.hourly_volume: 0.0,
                        ChannelConfiguration.daily_volume: 0.0
                    }, synchronize_session=False)

                    db.session.flush()
                    db.session.expire_all()

                    raw_tips_query = BlackboxRawData.query.filter_by(
                        test_id=test_id,
                        device_id=device_id
                    ).order_by(
                        BlackboxRawData.tip_number.asc(),
                        BlackboxRawData.timestamp.asc(),
                        BlackboxRawData.id.asc()
                    ).yield_per(1000)

                    handler = BlackBoxHandler(port="")
                    handler.app = current_app._get_current_object()
                    handler.test_id = test_id
                    handler.id = device_id

                    for tip in raw_tips_query:
                        tip_data = {
                            "tip_number": tip.tip_number,
                            "timestamp": tip.timestamp,
                            "seconds_elapsed": tip.seconds_elapsed,
                            "channel_number": tip.channel_number,
                            "temperature": tip.temperature,
                            "pressure": tip.pressure
                        }
                        handler.calculateEventLogTip(tip_data, reprocess_mode=True, commit_changes=False)

        db.session.commit()
        
        return jsonify({
            "success": True,
            "message": f"Created/updated {len(created_configs)} channel configurations"
        }), 201
        
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 400


@devices_tests_bp.route("/api/v1/tests/<int:test_id>/chimera-configuration", methods=['POST'])
@jwt_required()
@require_role(['admin', 'operator'])
def create_chimera_configuration(test_id):
    """Create or update Chimera configuration for a test"""
    try:
        data = request.get_json()
        device_id = data.get('device_id')

        if not device_id:
            return jsonify({"error": "device_id is required"}), 400

        # Check if configuration already exists
        existing = ChimeraConfiguration.query.filter_by(
            test_id=test_id,
            device_id=device_id
        ).first()

        recirculation_mode = data.get('recirculation_mode', 'off')
        recirculation_delay_seconds = data.get('recirculation_delay_seconds')
        recirculation_duration_seconds = data.get('recirculation_duration_seconds')

        # Validate: periodic mode requires a delay and a run duration to be set
        if recirculation_mode == 'periodic' and (not recirculation_delay_seconds or recirculation_delay_seconds <= 0):
            return jsonify({"error": "Periodic recirculation requires a delay time to be set"}), 400
        if recirculation_mode == 'periodic' and (not recirculation_duration_seconds or recirculation_duration_seconds <= 0):
            return jsonify({"error": "Periodic recirculation requires a run duration to be set"}), 400

        # Electrochemical sensors are only read while recirculating
        ec_service_sequence = data.get('ec_service_sequence') if recirculation_mode != 'off' else None
        if ec_service_sequence is not None:
            if not isinstance(ec_service_sequence, str) or not re.fullmatch(r'[01]{4}', ec_service_sequence):
                return jsonify({"error": "ec_service_sequence must be 4 digits, each 0 or 1"}), 400

        if existing:
            # Update existing
            existing.flush_time_seconds = data.get('flush_time_seconds', 30.0)
            existing.recirculation_mode = recirculation_mode
            existing.recirculation_delay_seconds = recirculation_delay_seconds
            existing.recirculation_duration_seconds = recirculation_duration_seconds
            existing.service_sequence = data.get('service_sequence', '111111111111111')
            existing.ec_service_sequence = ec_service_sequence
            chimera_config = existing
        else:
            # Create new
            chimera_config = ChimeraConfiguration(
                test_id=test_id,
                device_id=device_id,
                flush_time_seconds=data.get('flush_time_seconds', 30.0),
                recirculation_mode=recirculation_mode,
                recirculation_delay_seconds=recirculation_delay_seconds,
                recirculation_duration_seconds=recirculation_duration_seconds,
                service_sequence=data.get('service_sequence', '111111111111111'),
                ec_service_sequence=ec_service_sequence
            )
            db.session.add(chimera_config)

        db.session.flush()  # Get the ID for channel configs

        # Handle per-channel configurations for ALL channels in service
        service_sequence = data.get('service_sequence', '111111111111111')
        channel_settings = data.get('channel_settings', {})

        for i in range(15):
            channel_num = i + 1
            is_in_service = service_sequence[i] == '1' if i < len(service_sequence) else True

            # Get settings for this channel (may be empty)
            settings = channel_settings.get(str(channel_num), {})

            # Check if channel config exists
            existing_channel = ChimeraChannelConfiguration.query.filter_by(
                chimera_config_id=chimera_config.id,
                channel_number=channel_num
            ).first()

            if is_in_service:
                # Create or update channel config for in-service channels
                open_time = float(settings.get('openTime', 600.0)) if settings.get('openTime') else 600.0
                volume_threshold = float(settings.get('volumeThreshold')) if settings.get('volumeThreshold') else None

                if existing_channel:
                    existing_channel.open_time_seconds = open_time
                    existing_channel.volume_threshold_ml = volume_threshold
                else:
                    channel_config = ChimeraChannelConfiguration(
                        chimera_config_id=chimera_config.id,
                        channel_number=channel_num,
                        open_time_seconds=open_time,
                        volume_threshold_ml=volume_threshold
                    )
                    db.session.add(channel_config)
            else:
                # Remove channel config if not in service
                if existing_channel:
                    db.session.delete(existing_channel)

        db.session.commit()

        return jsonify({
            "success": True,
            "chimera_config_id": chimera_config.id,
            "message": "Chimera configuration saved"
        }), 201

    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 400


@devices_tests_bp.route("/api/v1/tests/upload-csv", methods=['POST'])
@jwt_required()
@require_role(['admin', 'operator'])
def upload_csv_configuration():
    """Parse CSV file and return channel configurations"""
    try:
        import csv
        import io
        
        if 'file' not in request.files:
            return jsonify({"error": "No file provided"}), 400
        
        file = request.files['file']
        if file.filename == '':
            return jsonify({"error": "No file selected"}), 400
        
        if not file.filename.lower().endswith('.csv'):
            return jsonify({"error": "File must be a CSV"}), 400
        
        # Read and parse CSV (support BOM + comma/semicolon/tab delimiters)
        raw_bytes = file.stream.read()
        try:
            text_content = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            text_content = raw_bytes.decode("latin-1")

        sample_text = text_content[:4096]
        try:
            dialect = csv.Sniffer().sniff(sample_text, delimiters=[',', ';', '\t'])
            delimiter = dialect.delimiter
        except csv.Error:
            # Sniffing failed (e.g. single-column file): fall back to the
            # uploader's configured CSV delimiter preference
            user = User.query.get(get_jwt_identity())
            delimiter = user.csv_delimiter if user and user.csv_delimiter else ','

        stream = io.StringIO(text_content, newline=None)
        csv_reader = csv.DictReader(stream, delimiter=delimiter)
        
        configurations = []
        next_channel_number = 1

        def normalize_header(header):
            return ' '.join(str(header or '').strip().lower().replace('_', ' ').split())

        def get_row_value(normalized_row, *aliases):
            for alias in aliases:
                normalized_alias = normalize_header(alias)
                if normalized_alias in normalized_row:
                    return normalized_row.get(normalized_alias, '')
            return ''

        def parse_bool(value, default=False):
            if value is None:
                return default
            text = str(value).strip()
            if text == '':
                return default
            lowered = text.lower()
            if lowered in ['1', 'true', 'yes', 'y', 'on']:
                return True
            if lowered in ['0', 'false', 'no', 'n', 'off']:
                return False
            try:
                return float(text) != 0.0
            except ValueError:
                raise ValueError(f"Invalid boolean value: {value}")

        def parse_float(value, default=0.0):
            if value is None:
                return default
            text = str(value).strip()
            if text == '':
                return default
            return float(text)

        def parse_optional_channel(value):
            text = str(value or '').strip()
            if text == '':
                return None
            parsed = int(text)
            if parsed < 1 or parsed > 15:
                raise ValueError("Channel number must be between 1 and 15")
            return parsed

        if not csv_reader.fieldnames:
            return jsonify({"error": "CSV file has no headers"}), 400

        normalized_headers = {normalize_header(name) for name in csv_reader.fieldnames if name is not None}
        required_header_groups = [
            {'channel number', 'sample description'},
            {'in service'},
            {'inoculum only'},
            {'inoculum mass vs (g)'},
            {'sample mass vs (g)'},
            {'tumbler volume (ml)'}
        ]
        for group in required_header_groups:
            if normalized_headers.isdisjoint(group):
                expected = ' / '.join(sorted(group))
                return jsonify({"error": f"Missing expected CSV header: {expected}"}), 400

        for row_num, row in enumerate(csv_reader, start=1):
            try:
                normalized_row = {
                    normalize_header(key): ('' if value is None else str(value).strip())
                    for key, value in row.items()
                }
                if not any(normalized_row.values()):
                    continue

                channel_text = get_row_value(
                    normalized_row,
                    'channel number',
                    'channel_number',
                    'channel'
                )
                sample_description = get_row_value(
                    normalized_row,
                    'sample description',
                    'sample name',
                    'description'
                )
                identifier = sample_description or channel_text

                if str(identifier).strip().lower() == 'end of data':
                    break

                in_service_raw = get_row_value(normalized_row, 'in service', 'active')
                inoculum_only = parse_bool(get_row_value(normalized_row, 'inoculum only'), default=False)
                inoculum_weight = parse_float(get_row_value(normalized_row, 'inoculum mass vs (g)'), default=0.0)
                substrate_weight_input = parse_float(get_row_value(normalized_row, 'sample mass vs (g)'), default=0.0)
                tumbler_volume = parse_float(get_row_value(normalized_row, 'tumbler volume (ml)'), default=0.0)
                chimera_channel = parse_optional_channel(get_row_value(normalized_row, 'chimera channel'))

                # If "In service" is blank but row has meaningful values, treat as active.
                inferred_in_service = any([
                    inoculum_weight > 0,
                    substrate_weight_input > 0,
                    tumbler_volume > 0,
                    chimera_channel is not None,
                    inoculum_only
                ])
                in_service = parse_bool(in_service_raw, default=inferred_in_service)

                explicit_channel = parse_optional_channel(channel_text)
                effective_channel = explicit_channel if explicit_channel is not None else next_channel_number
                if explicit_channel is None:
                    next_channel_number += 1

                if effective_channel < 1 or effective_channel > 15:
                    continue

                substrate_weight = 0.0 if inoculum_only else substrate_weight_input
                note_text = sample_description if sample_description else str(effective_channel)

                configurations.append({
                    'channel_number': effective_channel,
                    'inoculum_weight_grams': inoculum_weight,
                    'substrate_weight_grams': substrate_weight,
                    'tumbler_volume': tumbler_volume,
                    'is_control': inoculum_only,
                    'chimera_channel': chimera_channel,
                    'in_service': in_service,
                    'notes': note_text
                })
            except (ValueError, KeyError) as e:
                return jsonify({"error": f"Invalid data in row {row_num}: {str(e)}"}), 400
        
        return jsonify({
            "success": True,
            "configurations": configurations,
            "message": f"Parsed {len(configurations)} channel configurations from CSV"
        }), 200
        
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@devices_tests_bp.route("/api/v1/tests/<int:test_id>", methods=['DELETE'])
@jwt_required()
@require_role(['admin', 'operator'])
def delete_test(test_id):
    """Delete a test and all associated data"""
    try:
        test = Test.query.get(test_id)
        if not test:
            return jsonify({"error": "Test not found"}), 404

        if test.status == 'running':
            return jsonify({"error": "Cannot delete a running test. Stop it first."}), 400

        # Save test name for audit log before deletion
        test_name = test.name

        # Delete associated data (cascading deletes should handle this if models are set up correctly,
        # but explicit deletion is safer)

        # 1. Delete Channel Configurations
        ChannelConfiguration.query.filter_by(test_id=test_id).delete()

        # 2. Delete Chimera Configurations (and cascade to ChimeraChannelConfiguration)
        chimera_configs = ChimeraConfiguration.query.filter_by(test_id=test_id).all()
        for cc in chimera_configs:
            ChimeraChannelConfiguration.query.filter_by(chimera_config_id=cc.id).delete()
            db.session.delete(cc)

        # 3. Delete Data (Event Logs, Raw Data) - This might be heavy, consider async or restrictions
        BlackBoxEventLogData.query.filter_by(test_id=test_id).delete()
        BlackboxRawData.query.filter_by(test_id=test_id).delete()
        ChimeraRawData.query.filter_by(test_id=test_id).delete()

        # 4. Clear device active_test_id if pointing to this test (should be cleared on stop, but safety check)
        devices = Device.query.filter_by(active_test_id=test_id).all()
        for device in devices:
            device.active_test_id = None
            device.logging = False

        # 5. Delete Test
        db.session.delete(test)
        db.session.commit()

        # Create audit log entry
        user_id = get_jwt_identity()
        user = User.query.get(int(user_id))
        audit_log = AuditLog(
            user_id=int(user_id),
            action='delete_test',
            target_type='test',
            target_id=test_id,
            details=f"Deleted test '{test_name}' (ID: {test_id}) by {user.username if user else 'Unknown'}"
        )
        db.session.add(audit_log)
        db.session.commit()

        return jsonify({"success": True, "message": "Test deleted successfully"}), 200

    except Exception as e:
        db.session.rollback()
        return internal_error(e)


# Column-header translations for test data downloads. The frontend passes its
# UI language as ?lang=..; keys match the English headers and unknown headers
# or languages fall back to English.
DOWNLOAD_HEADER_TRANSLATIONS = {
    'de': {
        'Timestamp': 'Zeitstempel', 'Device': 'Gerät', 'Channel': 'Kanal',
        'Channel Name': 'Kanalname', 'Days': 'Tage', 'Hours': 'Stunden', 'Minutes': 'Minuten',
        'Tumbler Volume': 'Tumbler-Volumen', 'Temperature (C)': 'Temperatur (C)',
        'Pressure (mbar)': 'Druck (mbar)', 'Cumulative Tips': 'Kumulierte Kippungen',
        'Volume This Tip STP': 'Volumen dieser Kippung STP', 'Total Volume STP': 'Gesamtvolumen STP',
        'Tips This Day': 'Kippungen dieses Tages', 'Volume This Day STP': 'Volumen dieses Tages STP',
        'Tips This Hour': 'Kippungen dieser Stunde', 'Volume This Hour STP': 'Volumen dieser Stunde STP',
        'Net Volume Per Gram': 'Nettovolumen pro Gramm', 'Tip Number': 'Kippungsnummer',
        'Seconds Elapsed': 'Verstrichene Sekunden', 'Gas': 'Gas', 'Peak Value': 'Spitzenwert',
        'Sensor Number': 'Sensornummer'
    },
    'es': {
        'Timestamp': 'Marca de tiempo', 'Device': 'Dispositivo', 'Channel': 'Canal',
        'Channel Name': 'Nombre del canal', 'Days': 'Días', 'Hours': 'Horas', 'Minutes': 'Minutos',
        'Tumbler Volume': 'Volumen del tambor', 'Temperature (C)': 'Temperatura (C)',
        'Pressure (mbar)': 'Presión (mbar)', 'Cumulative Tips': 'Rotaciones acumuladas',
        'Volume This Tip STP': 'Volumen de esta rotación STP', 'Total Volume STP': 'Volumen total STP',
        'Tips This Day': 'Rotaciones del día', 'Volume This Day STP': 'Volumen del día STP',
        'Tips This Hour': 'Rotaciones de la hora', 'Volume This Hour STP': 'Volumen de la hora STP',
        'Net Volume Per Gram': 'Volumen neto por gramo', 'Tip Number': 'Número de rotación',
        'Seconds Elapsed': 'Segundos transcurridos', 'Gas': 'Gas', 'Peak Value': 'Valor pico',
        'Sensor Number': 'Número de sensor'
    },
    'fr': {
        'Timestamp': 'Horodatage', 'Device': 'Appareil', 'Channel': 'Canal',
        'Channel Name': 'Nom du canal', 'Days': 'Jours', 'Hours': 'Heures', 'Minutes': 'Minutes',
        'Tumbler Volume': 'Volume du tambour', 'Temperature (C)': 'Température (C)',
        'Pressure (mbar)': 'Pression (mbar)', 'Cumulative Tips': 'Basculements cumulés',
        'Volume This Tip STP': 'Volume de ce basculement STP', 'Total Volume STP': 'Volume total STP',
        'Tips This Day': 'Basculements du jour', 'Volume This Day STP': 'Volume du jour STP',
        'Tips This Hour': "Basculements de l'heure", 'Volume This Hour STP': "Volume de l'heure STP",
        'Net Volume Per Gram': 'Volume net par gramme', 'Tip Number': 'Numéro de basculement',
        'Seconds Elapsed': 'Secondes écoulées', 'Gas': 'Gaz', 'Peak Value': 'Valeur de crête',
        'Sensor Number': 'Numéro de capteur'
    },
    'zh': {
        'Timestamp': '时间戳', 'Device': '设备', 'Channel': '通道',
        'Channel Name': '通道名称', 'Days': '天', 'Hours': '小时', 'Minutes': '分钟',
        'Tumbler Volume': '翻斗容积', 'Temperature (C)': '温度 (C)',
        'Pressure (mbar)': '压力 (mbar)', 'Cumulative Tips': '累计翻斗次数',
        'Volume This Tip STP': '本次翻斗体积 STP', 'Total Volume STP': '总体积 STP',
        'Tips This Day': '当日翻斗次数', 'Volume This Day STP': '当日体积 STP',
        'Tips This Hour': '当小时翻斗次数', 'Volume This Hour STP': '当小时体积 STP',
        'Net Volume Per Gram': '每克净体积', 'Tip Number': '翻斗编号',
        'Seconds Elapsed': '经过秒数', 'Gas': '气体', 'Peak Value': '峰值',
        'Sensor Number': '传感器编号'
    }
}


@devices_tests_bp.route("/api/v1/tests/<int:test_id>/download", methods=['GET'])
@jwt_required()
def download_test_data(test_id):
    """Download test data. Auto-detects available data:
    - Both GFM and Chimera -> ZIP file with 2 CSVs
    - Only GFM -> GFM CSV
    - Only Chimera -> Chimera CSV
    """
    try:
        import io
        import csv
        import zipfile
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        from flask import send_file

        test = Test.query.get(test_id)
        if not test:
            return jsonify({"error": "Test not found"}), 404

        # Get current user's CSV delimiter preference
        user_id = get_jwt_identity()
        user = User.query.get(user_id)
        csv_delimiter = user.csv_delimiter if user else ','

        # Timestamps are stored as UTC epoch seconds. When the user prefers
        # local time the frontend passes its IANA timezone as ?tz=...; without
        # it we format in UTC with an explicit suffix. Format matches the UI
        # display ('YYYY-MM-DD HH:MM:SS').
        display_tz = timezone.utc
        tz_suffix = ' UTC'
        tz_name = request.args.get('tz')
        if tz_name:
            try:
                display_tz = ZoneInfo(tz_name)
                tz_suffix = ''
            except (KeyError, ValueError):
                pass

        def format_ts(epoch_seconds):
            if epoch_seconds is None:
                return ''
            return datetime.fromtimestamp(epoch_seconds, tz=display_tz).strftime('%Y-%m-%d %H:%M:%S') + tz_suffix

        # 1. Fetch BlackBox Event Log Data
        bb_events = db.session.query(
            BlackBoxEventLogData, Device.name
        ).join(
            Device, BlackBoxEventLogData.device_id == Device.id
        ).filter(
            BlackBoxEventLogData.test_id == test_id
        ).order_by(BlackBoxEventLogData.timestamp).all()

        # 2. Fetch BlackBox Raw Data
        bb_raw = db.session.query(
            BlackboxRawData, Device.name
        ).join(
            Device, BlackboxRawData.device_id == Device.id
        ).filter(
            BlackboxRawData.test_id == test_id
        ).order_by(BlackboxRawData.timestamp).all()

        # 3. Fetch Chimera Data
        chimera_data = db.session.query(
            ChimeraRawData, Device.name
        ).join(
            Device, ChimeraRawData.device_id == Device.id
        ).filter(
            ChimeraRawData.test_id == test_id
        ).order_by(ChimeraRawData.timestamp).all()

        has_bb_events = len(bb_events) > 0
        has_bb_raw = len(bb_raw) > 0
        has_chimera = len(chimera_data) > 0

        # When event log data exists, raw data is redundant (same tips, less processing).
        # Only use raw data as a fallback when no event log exists.
        if has_bb_events:
            has_bb_raw = False

        # The PLC contributes settings rather than rows: how the machine was
        # driven for this test. Exported as CSV like everything else in the
        # bundle, so it opens in the same spreadsheet rather than needing a JSON
        # parser; the structured form stays available from the API endpoint.
        # One row per unit per configuration version, so the timeline reads top
        # to bottom.
        from routes.plc import plc_configurations_for_test
        plc_configs = plc_configurations_for_test(test_id)
        has_plc = len(plc_configs) > 0

        def _plc_setting_text(unit_type, u):
            if unit_type == 'heater':
                return f"{u.get('target', 0)} C" if u.get('target') else 'off'
            if unit_type == 'mixer':
                mode = u.get('mode', 0)
                if mode == 0:
                    return 'off'
                if mode == 1:
                    return 'always on'
                return f"timed {u.get('on_for', 0)}s on / {u.get('off_for', 0)}s off"
            if unit_type == 'feeder':
                return (f"{u.get('on_for', 0)}s every {u.get('off_for_minutes', 0)} min"
                        if u.get('on_for') else 'paused')
            return f"{u.get('pre_feed', 0)}s pre-feed" if u.get('pre_feed') else 'paused'

        def build_plc_rows():
            rows = []
            for cfg in plc_configs:
                for version in cfg.get('history', []):
                    settings = version.get('settings', {})
                    for unit_type, key in (('heater', 'heaters'), ('mixer', 'mixers'),
                                           ('feeder', 'feeders'), ('agitator', 'agitators')):
                        for u in settings.get(key, []):
                            rows.append([
                                cfg.get('device_name'),
                                version.get('sequence'),
                                version.get('recorded_at'),
                                version.get('change'),
                                unit_type,
                                u.get('number'),
                                _plc_setting_text(unit_type, u),
                            ])
            return rows

        plc_header = ['device', 'version', 'recorded_at', 'change',
                      'unit_type', 'unit_number', 'setting']

        if not has_bb_events and not has_bb_raw and not has_chimera and not has_plc:
             return jsonify({"error": "No data found for this test"}), 404

        # Helper to create CSV string
        def create_csv_string(header, rows, row_mapper, delimiter=','):
            output = io.StringIO()
            writer = csv.writer(output, delimiter=delimiter)
            writer.writerow(header)
            for row in rows:
                writer.writerow(row_mapper(row))
            return output.getvalue()

        # Mappers
        def map_bb_event(item):
            event, device_name = item
            return [
                format_ts(event.timestamp),
                device_name,
                event.channel_number,
                event.channel_name,
                event.days,
                event.hours,
                event.minutes,
                event.tumbler_volume,
                event.temperature,
                event.pressure,
                event.cumulative_tips,
                event.volume_this_tip_stp,
                event.total_volume_stp,
                event.tips_this_day,
                event.volume_this_day_stp,
                event.tips_this_hour,
                event.volume_this_hour_stp,
                event.net_volume_per_gram
            ]

        def map_bb_raw(item):
            row, device_name = item
            return [
                format_ts(row.timestamp),
                device_name,
                row.channel_number,
                row.tip_number,
                row.seconds_elapsed,
                row.temperature,
                row.pressure
            ]

        def map_chimera(item):
            row, device_name = item
            return [
                format_ts(row.timestamp),
                device_name,
                row.channel_number,
                row.gas_name,
                row.peak_value,
                row.sensor_number
            ]

        # Localise column headers to the user's chosen export-header language.
        # English ('en') and any unknown header keep the original English text.
        export_lang = user.export_header_language if user else 'en'
        header_map = DOWNLOAD_HEADER_TRANSLATIONS.get(export_lang, {})
        def tr_header(header):
            return [header_map.get(col, col) for col in header]

        bb_event_header = tr_header([
            'Timestamp', 'Device', 'Channel', 'Channel Name', 'Days', 'Hours', 'Minutes',
            'Tumbler Volume', 'Temperature (C)', 'Pressure (mbar)', 'Cumulative Tips',
            'Volume This Tip STP', 'Total Volume STP', 'Tips This Day',
            'Volume This Day STP', 'Tips This Hour', 'Volume This Hour STP', 'Net Volume Per Gram'
        ])

        bb_raw_header = tr_header([
            'Timestamp', 'Device', 'Channel', 'Tip Number', 'Seconds Elapsed', 'Temperature (C)', 'Pressure (mbar)'
        ])

        chimera_header = tr_header(['Timestamp', 'Device', 'Channel', 'Gas', 'Peak Value', 'Sensor Number'])

        # Logic for return
        # If multiple types exist, ZIP them.
        # If only one type exists, return single CSV.
        
        sources_count = sum([has_bb_events, has_bb_raw, has_chimera, has_plc])

        if sources_count > 1:
            # Create ZIP
            zip_buffer = io.BytesIO()
            with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zf:
                if has_plc:
                    csv_data = create_csv_string(plc_header, build_plc_rows(), lambda r: r, csv_delimiter)
                    zf.writestr(f"{test.name}_plc_configuration.csv", csv_data)

                if has_bb_events:
                    csv_data = create_csv_string(bb_event_header, bb_events, map_bb_event, csv_delimiter)
                    zf.writestr(f"{test.name}_gfm_events.csv", csv_data)

                if has_bb_raw:
                    csv_data = create_csv_string(bb_raw_header, bb_raw, map_bb_raw, csv_delimiter)
                    zf.writestr(f"{test.name}_gfm_raw.csv", csv_data)

                if has_chimera:
                    csv_data = create_csv_string(chimera_header, chimera_data, map_chimera, csv_delimiter)
                    zf.writestr(f"{test.name}_chimera.csv", csv_data)

            zip_buffer.seek(0)
            return send_file(
                zip_buffer,
                mimetype='application/zip',
                as_attachment=True,
                download_name=f"{test.name}_data.zip"
            )

        elif has_plc and sources_count == 1:
            csv_content = create_csv_string(plc_header, build_plc_rows(), lambda r: r, csv_delimiter)
            return send_file(
                io.BytesIO(csv_content.encode()),
                mimetype='text/csv',
                as_attachment=True,
                download_name=f"{test.name}_plc_configuration.csv"
            )

        elif has_bb_events:
            # Return BlackBox Events CSV
            csv_content = create_csv_string(bb_event_header, bb_events, map_bb_event, csv_delimiter)
            return send_file(
                io.BytesIO(csv_content.encode()),
                mimetype='text/csv',
                as_attachment=True,
                download_name=f"{test.name}_gfm_events.csv"
            )

        elif has_bb_raw:
             # Return BlackBox Raw CSV
            csv_content = create_csv_string(bb_raw_header, bb_raw, map_bb_raw, csv_delimiter)
            return send_file(
                io.BytesIO(csv_content.encode()),
                mimetype='text/csv',
                as_attachment=True,
                download_name=f"{test.name}_gfm_raw.csv"
            )

        elif has_chimera:
             # Return Chimera CSV
            csv_content = create_csv_string(chimera_header, chimera_data, map_chimera, csv_delimiter)
            return send_file(
                io.BytesIO(csv_content.encode()),
                mimetype='text/csv',
                as_attachment=True,
                download_name=f"{test.name}_chimera.csv"
            )

    except Exception as e:
        return internal_error(e)
