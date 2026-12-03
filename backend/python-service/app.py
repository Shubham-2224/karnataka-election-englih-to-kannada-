from flask import Flask, request, jsonify, send_file
from flask.helpers import send_from_directory
from flask_cors import CORS
import os
import json
import traceback
import logging
import shutil
import threading
import time
from datetime import datetime, timedelta
from werkzeug.utils import secure_filename
from werkzeug.security import safe_join
from uuid import uuid4
from dotenv import load_dotenv

# Load environment variables BEFORE importing the extractor, so TESSERACT_CMD,
# OCR_WORKERS, TRANSLATION_ENABLED etc. from .env are seen by it.
load_dotenv()

from extractor import extract_grid_vertical
from excel_generator import generate_excel
from task_manager import task_manager

# Configure Tesseract path early (critical for systemd services)
try:
    import pytesseract
    tesseract_cmd = os.getenv('TESSERACT_CMD')
    if tesseract_cmd and os.path.exists(tesseract_cmd):
        pytesseract.pytesseract.tesseract_cmd = tesseract_cmd
        print(f"Tesseract configured: {tesseract_cmd}")
    elif os.name != 'nt':  # Linux/Unix
        for path in ['/usr/bin/tesseract', '/usr/local/bin/tesseract']:
            if os.path.exists(path):
                pytesseract.pytesseract.tesseract_cmd = path
                print(f"Tesseract found: {path}")
                break
except ImportError:
    pass  # pytesseract not imported yet, will be set in modules

# Configure logging - Optimized for performance
LOG_LEVEL = os.getenv('LOG_LEVEL', 'WARNING').upper()  # Default to WARNING (less verbose)
ENABLE_CONSOLE_LOG = os.getenv('ENABLE_CONSOLE_LOG', 'False').lower() == 'true'

# Only log to file by default (faster, less terminal clutter)
# Every path is anchored to this file's folder, so the server behaves the same
# no matter which directory it is started from.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
handlers = [logging.FileHandler(os.path.join(BASE_DIR, 'app.log'))]
if ENABLE_CONSOLE_LOG:
    handlers.append(logging.StreamHandler())

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.WARNING),
    format='%(asctime)s - %(levelname)s - %(message)s',  # Simpler format
    handlers=handlers
)
logger = logging.getLogger(__name__)

# Reduce Flask's verbose logging
logging.getLogger('werkzeug').setLevel(logging.ERROR)  # Only show errors
logging.getLogger('urllib3').setLevel(logging.ERROR)
logging.getLogger('PIL').setLevel(logging.ERROR)

# Suppress PaddleOCR/PaddlePaddle verbose output
logging.getLogger('ppocr').setLevel(logging.ERROR)
logging.getLogger('paddle').setLevel(logging.ERROR)
logging.getLogger('paddleocr').setLevel(logging.ERROR)
os.environ['GLOG_minloglevel'] = '3'  # Suppress PaddlePaddle C++ logs

app = Flask(__name__)

# CORS Configuration - Allow access from any origin for AWS instances with dynamic IPs
# For production, set ALLOWED_ORIGINS environment variable to restrict access
ALLOWED_ORIGINS = os.getenv('ALLOWED_ORIGINS', '*')
if ALLOWED_ORIGINS == '*':
    CORS(app, resources={r"/*": {"origins": "*"}})
else:
    CORS(app, origins=ALLOWED_ORIGINS.split(','))

# Configuration
UPLOAD_FOLDER = os.path.join(BASE_DIR, 'uploads')
OUTPUT_FOLDER = os.path.join(BASE_DIR, 'outputs')
ALLOWED_EXTENSIONS = {'pdf'}

# Create necessary directories
for folder in [UPLOAD_FOLDER, OUTPUT_FOLDER]:
    if not os.path.exists(folder):
        os.makedirs(folder)

app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['OUTPUT_FOLDER'] = OUTPUT_FOLDER
# Updated to handle large PDFs up to 500MB
app.config['MAX_CONTENT_LENGTH'] = 500 * 1024 * 1024  # 500MB

# Store uploaded files and configurations
uploaded_files = {}  # {fileId: {'filepath': path, 'created_at': datetime}}
configurations = {}  # {configId: config}
extraction_results = {}  # {excelId: {'excelPath': path, 'recordsExtracted': count, 'created_at': datetime}}

# File retention period (in hours)
FILE_RETENTION_HOURS = int(os.getenv('FILE_RETENTION_HOURS', '24'))

# Optional access control: set API_KEYS=key1,key2 in .env to require a key on
# every /api request (header "X-API-Key" or "?key=" for downloads).
# Leave it unset for an open, local-network install.
API_KEYS = {k.strip() for k in os.getenv('API_KEYS', '').split(',') if k.strip()}
SERVER_PORT = int(os.getenv('PORT', '5000'))


@app.before_request
def require_api_key():
    if not API_KEYS or request.method == 'OPTIONS':
        return None
    if not (request.path.startswith('/api/') or request.path == '/test-ocr'):
        return None                      # frontend files and /health stay public
    supplied = request.headers.get('X-API-Key') or request.args.get('key', '')
    if supplied not in API_KEYS:
        return jsonify({'success': False, 'error': 'Invalid or missing API key', 'error_code': 'UNAUTHORIZED'}), 401
    return None

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def get_disk_space_mb(path):
    """Get available disk space in MB for the given path"""
    try:
        stat = shutil.disk_usage(path)
        available_mb = stat.free / (1024 * 1024)
        return available_mb
    except Exception as e:
        logger.warning(f"Could not get disk space: {e}")
        return None

def cleanup_old_files(aggressive=False):
    """
    Remove files older than FILE_RETENTION_HOURS
    If aggressive=True, delete ALL files (use when disk is full)
    
    Returns: (files_deleted, space_freed_mb)
    """
    files_deleted = 0
    space_freed = 0
    cutoff_time = datetime.now() - timedelta(hours=FILE_RETENTION_HOURS)
    
    # Clean uploaded files
    for file_id in list(uploaded_files.keys()):
        file_info = uploaded_files[file_id]
        should_delete = aggressive or (file_info.get('created_at', datetime.now()) < cutoff_time)
        
        if should_delete:
            filepath = file_info['filepath']
            try:
                if os.path.exists(filepath):
                    size = os.path.getsize(filepath)
                    os.remove(filepath)
                    space_freed += size
                    files_deleted += 1
                    logger.debug(f"Deleted {'all' if aggressive else 'old'} upload: {filepath}")
                del uploaded_files[file_id]
            except Exception as e:
                logger.error(f"Error deleting file {filepath}: {e}")
    
    # Clean extraction results
    for excel_id in list(extraction_results.keys()):
        result_info = extraction_results[excel_id]
        should_delete = aggressive or (result_info.get('created_at', datetime.now()) < cutoff_time)
        
        if should_delete:
            excel_path = result_info['excelPath']
            try:
                if os.path.exists(excel_path):
                    size = os.path.getsize(excel_path)
                    os.remove(excel_path)
                    space_freed += size
                    files_deleted += 1
                    logger.debug(f"Deleted {'all' if aggressive else 'old'} output: {excel_path}")
                del extraction_results[excel_id]
            except Exception as e:
                logger.error(f"Error deleting file {excel_path}: {e}")
    
    # Also clean files directly from folders (in case they're orphaned)
    for folder in [UPLOAD_FOLDER, OUTPUT_FOLDER]:
        if os.path.exists(folder):
            try:
                for filename in os.listdir(folder):
                    filepath = os.path.join(folder, filename)
                    if os.path.isfile(filepath):
                        try:
                            file_mtime = datetime.fromtimestamp(os.path.getmtime(filepath))
                            should_delete = aggressive or (file_mtime < cutoff_time)
                            
                            if should_delete:
                                size = os.path.getsize(filepath)
                                os.remove(filepath)
                                space_freed += size
                                files_deleted += 1
                                logger.debug(f"Deleted {'all' if aggressive else 'old'} file: {filepath}")
                        except Exception as e:
                            logger.warning(f"Could not delete {filepath}: {e}")
            except Exception as e:
                logger.warning(f"Error cleaning folder {folder}: {e}")
    
    space_freed_mb = space_freed / (1024 * 1024)
    if files_deleted > 0:
        logger.debug(f"Cleanup: {files_deleted} files, {space_freed_mb:.2f} MB freed")
    return files_deleted, space_freed_mb

def validate_grid_config(config):
    """
    Validate grid configuration to prevent crashes
    Returns: (valid, error_message)
    """
    try:
        grid = config.get('grid', {})
        
        # Check required fields
        if not grid:
            return False, "Grid configuration is required"
        
        # Validate grid position and size
        x = grid.get('x', 0)
        y = grid.get('y', 0)
        width = grid.get('width', 0)
        height = grid.get('height', 0)
        rows = grid.get('rows', 1)
        cols = grid.get('columns', 1)
        
        # Bounds checking
        if not (0 <= x <= 10000):
            return False, f"Invalid grid x position: {x} (must be 0-10000)"
        if not (0 <= y <= 10000):
            return False, f"Invalid grid y position: {y} (must be 0-10000)"
        if not (10 <= width <= 10000):
            return False, f"Invalid grid width: {width} (must be 10-10000)"
        if not (10 <= height <= 10000):
            return False, f"Invalid grid height: {height} (must be 10-10000)"
        if not (1 <= rows <= 50):
            return False, f"Invalid rows: {rows} (must be 1-50)"
        if not (1 <= cols <= 20):
            return False, f"Invalid columns: {cols} (must be 1-20)"
        
        # Validate skip settings
        skip_start = config.get('skipPagesStart', 0)
        skip_end = config.get('skipPagesEnd', 0)
        skip_header = config.get('skipHeaderHeight', 0)
        skip_footer = config.get('skipFooterHeight', 0)
        
        if not (0 <= skip_start <= 100):
            return False, f"Invalid skipPagesStart: {skip_start}"
        if not (0 <= skip_end <= 100):
            return False, f"Invalid skipPagesEnd: {skip_end}"
        if not (0 <= skip_header <= 5000):
            return False, f"Invalid skipHeaderHeight: {skip_header}"
        if not (0 <= skip_footer <= 5000):
            return False, f"Invalid skipFooterHeight: {skip_footer}"
        
        return True, ""
    except Exception as e:
        return False, f"Invalid configuration format: {str(e)}"

@app.route('/health', methods=['GET'])
def health():
    """Health check endpoint"""
    disk_space = get_disk_space_mb(UPLOAD_FOLDER)
    status = {
        'status': 'ok',
        'message': 'Python extraction service running',
        'disk_space_mb': round(disk_space, 2) if disk_space else None
    }
    if disk_space is not None and disk_space < 100:
        status['warning'] = f'Low disk space: {disk_space:.1f} MB available'
    return jsonify(status)

@app.route('/api/server-info', methods=['GET'])
def server_info():
    """Get server information including IP addresses"""
    import socket
    import urllib.request
    
    info = {
        'hostname': socket.gethostname(),
        'private_ip': None,
        'public_ip': None,
        'port': SERVER_PORT
    }
    
    try:
        # Get private IP (local network IP)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        info['private_ip'] = s.getsockname()[0]
        s.close()
    except Exception as e:
        logger.warning(f"Could not get private IP: {e}")
    
    try:
        # Try to get public IP from AWS metadata service (works on EC2)
        urllib.request.urlopen('http://169.254.169.254/latest/meta-data/public-ipv4', timeout=1)
        public_ip = urllib.request.urlopen('http://169.254.169.254/latest/meta-data/public-ipv4', timeout=1).read().decode('utf-8')
        info['public_ip'] = public_ip
    except:
        # If not on AWS or metadata service unavailable, try external service
        try:
            public_ip = urllib.request.urlopen('https://api.ipify.org', timeout=2).read().decode('utf-8')
            info['public_ip'] = public_ip
        except Exception as e:
            logger.warning(f"Could not get public IP: {e}")
    
    return jsonify(info)

@app.route('/api/cleanup-files', methods=['POST'])
def cleanup_files_endpoint():
    """
    Manually trigger file cleanup
    
    Request (optional):
        - aggressive: true/false (default: false)
            If true, deletes ALL files regardless of age
    
    Response:
        - files_deleted: Number of files deleted
        - space_freed_mb: Space freed in MB
    """
    try:
        data = request.get_json() or {}
        aggressive = data.get('aggressive', False)
        
        files_deleted, space_freed_mb = cleanup_old_files(aggressive=aggressive)
        
        # Get current disk space
        disk_space = get_disk_space_mb(UPLOAD_FOLDER)
        
        return jsonify({
            'success': True,
            'files_deleted': files_deleted,
            'space_freed_mb': round(space_freed_mb, 2),
            'disk_space_mb': round(disk_space, 2) if disk_space else None,
            'message': f'Cleanup completed. {files_deleted} files deleted, {space_freed_mb:.2f} MB freed.'
        })
    except Exception as e:
        logger.error(f"Cleanup error: {str(e)}", exc_info=True)
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500



@app.route('/api/disk-space', methods=['GET'])
def get_disk_space_endpoint():
    """Get current disk space information"""
    try:
        disk_space = get_disk_space_mb(UPLOAD_FOLDER)
        
        # Count files in uploads and outputs
        upload_count = 0
        upload_size = 0
        output_count = 0
        output_size = 0
        
        if os.path.exists(UPLOAD_FOLDER):
            for filename in os.listdir(UPLOAD_FOLDER):
                filepath = os.path.join(UPLOAD_FOLDER, filename)
                if os.path.isfile(filepath):
                    upload_count += 1
                    upload_size += os.path.getsize(filepath)
        
        if os.path.exists(OUTPUT_FOLDER):
            for filename in os.listdir(OUTPUT_FOLDER):
                filepath = os.path.join(OUTPUT_FOLDER, filename)
                if os.path.isfile(filepath):
                    output_count += 1
                    output_size += os.path.getsize(filepath)
        
        return jsonify({
            'success': True,
            'disk_space_mb': round(disk_space, 2) if disk_space else None,
            'uploads': {
                'count': upload_count,
                'size_mb': round(upload_size / (1024 * 1024), 2)
            },
            'outputs': {
                'count': output_count,
                'size_mb': round(output_size / (1024 * 1024), 2)
            },
            'warning': disk_space is not None and disk_space < 100
        })
    except Exception as e:
        logger.error(f"Disk space check error: {str(e)}", exc_info=True)
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@app.route('/api/upload-pdf', methods=['POST'])
def upload_pdf():
    """
    Upload PDF file
    
    Request:
        - file: PDF file
    
    Response:
        - fileId: Unique file identifier
    """
    try:
        # Check disk space first
        disk_space = get_disk_space_mb(UPLOAD_FOLDER)
        if disk_space is not None and disk_space < 100:  # Less than 100MB free
            logger.warning(f"Low disk space: {disk_space:.2f} MB available")
            # Aggressive cleanup - delete ALL files
            files_deleted, space_freed = cleanup_old_files(aggressive=True)
            logger.info(f"Emergency cleanup: {files_deleted} files deleted, {space_freed:.2f} MB freed")
            
            # Check again
            disk_space = get_disk_space_mb(UPLOAD_FOLDER)
            if disk_space is not None and disk_space < 50:  # Still less than 50MB
                return jsonify({
                    'success': False,
                    'error': f'Disk space critically low. Only {disk_space:.1f} MB available. Please free up disk space and try again.',
                    'error_code': 'DISK_FULL'
                }), 507  # 507 Insufficient Storage
        
        # Run normal cleanup on each upload to manage disk space
        cleanup_old_files()
        
        if 'file' not in request.files:
            logger.warning("Upload attempt with no file")
            return jsonify({
                'success': False,
                'error': 'No file provided'
            }), 400
        
        file = request.files['file']
        
        if file.filename == '':
            logger.warning("Upload attempt with empty filename")
            return jsonify({
                'success': False,
                'error': 'No file selected'
            }), 400
        
        if not allowed_file(file.filename):
            logger.warning(f"Upload attempt with invalid file type: {file.filename}")
            return jsonify({
                'success': False,
                'error': 'Invalid file type. Only PDF files are allowed.'
            }), 400
        
        # Get file size before saving (estimate)
        file.seek(0, os.SEEK_END)
        file_size_estimate = file.tell()
        file.seek(0)  # Reset to beginning
        
        # Check if we have enough space for this file
        if disk_space is not None and disk_space < (file_size_estimate / (1024 * 1024) + 50):
            # Not enough space, try aggressive cleanup
            files_deleted, space_freed = cleanup_old_files(aggressive=True)
            disk_space = get_disk_space_mb(UPLOAD_FOLDER)
            
            if disk_space is not None and disk_space < (file_size_estimate / (1024 * 1024) + 50):
                return jsonify({
                    'success': False,
                    'error': f'Not enough disk space. File size: {file_size_estimate / (1024 * 1024):.1f} MB, Available: {disk_space:.1f} MB. Please free up space and try again.',
                    'error_code': 'INSUFFICIENT_SPACE'
                }), 507
        
        # Generate unique file ID
        file_id = str(uuid4())
        filename = secure_filename(f"{file_id}.pdf")
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        
        # Save file with error handling for disk space
        try:
            file.save(filepath)
            file_size = os.path.getsize(filepath)
        except OSError as e:
            if e.errno == 28:  # No space left on device
                # Try aggressive cleanup one more time
                logger.error("Disk full error during save, attempting emergency cleanup")
                cleanup_old_files(aggressive=True)
                
                # Try saving again
                try:
                    file.seek(0)  # Reset file pointer
                    file.save(filepath)
                    file_size = os.path.getsize(filepath)
                except OSError as e2:
                    if e2.errno == 28:
                        return jsonify({
                            'success': False,
                            'error': 'Disk is full. Please free up disk space and try again. All temporary files have been cleaned.',
                            'error_code': 'DISK_FULL'
                        }), 507
                    else:
                        raise
            else:
                raise
        
        # FIXED: Store file info with timestamp
        uploaded_files[file_id] = {
            'filepath': filepath,
            'created_at': datetime.now(),
            'original_filename': file.filename,
            'size': file_size
        }
        
        # Only log to file, not console (performance optimization)
        logger.debug(f"File uploaded: {filename} ({file_size / 1024 / 1024:.2f} MB)")
        
        return jsonify({
            'success': True,
            'fileId': file_id,
            'message': 'File uploaded successfully'
        })
    
    except OSError as e:
        if e.errno == 28:  # No space left on device
            logger.error("Disk full error during upload", exc_info=True)
            # Try emergency cleanup
            try:
                cleanup_old_files(aggressive=True)
            except:
                pass
            
            return jsonify({
                'success': False,
                'error': 'Disk is full. Please free up disk space and try again. Temporary files have been cleaned.',
                'error_code': 'DISK_FULL'
            }), 507
        else:
            logger.error(f"Upload error: {str(e)}", exc_info=True)
            return jsonify({
                'success': False,
                'error': f'File system error: {str(e)}'
            }), 500
    except Exception as e:
        logger.error(f"Upload error: {str(e)}", exc_info=True)
        error_msg = str(e)
        if 'No space left' in error_msg or 'disk' in error_msg.lower():
            error_msg = 'Disk is full. Please free up disk space and try again.'
        return jsonify({
            'success': False,
            'error': error_msg
        }), 500

@app.route('/api/configure-extraction', methods=['POST'])
def configure_extraction():
    """
    Configure extraction settings
    
    Request:
        - config: JSON with extraction configuration
    
    Response:
        - configId: Unique configuration identifier
    """
    try:
        config = request.get_json()
        
        if not config:
            logger.warning("Configuration attempt with no data")
            return jsonify({
                'success': False,
                'error': 'No configuration provided'
            }), 400
        
        # FIXED: Validate configuration
        valid, error_msg = validate_grid_config(config)
        if not valid:
            logger.warning(f"Invalid configuration: {error_msg}")
            return jsonify({
                'success': False,
                'error': error_msg
            }), 400
        
        # Generate unique config ID
        config_id = str(uuid4())
        
        # Store configuration
        configurations[config_id] = config
        
        logger.debug(f"Configuration stored: {config_id}")
        
        return jsonify({
            'success': True,
            'configId': config_id,
            'message': 'Configuration saved successfully'
        })
    
    except Exception as e:
        logger.error(f"Configuration error: {str(e)}", exc_info=True)
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

def _resolve_extraction_request():
    """
    Validate an extraction request and locate its PDF.
    Returns (context, None) or (None, (json_response, status)).
    """
    data = request.get_json(silent=True) or {}
    config_id = data.get('configId')
    if not config_id:
        return None, (jsonify({'success': False, 'error': 'configId is required'}), 400)

    config = configurations.get(config_id)
    if not config:
        return None, (jsonify({'success': False, 'error': 'Configuration not found'}), 404)

    file_id = config.get('fileId')
    if not file_id:
        return None, (jsonify({'success': False, 'error': 'fileId not found in configuration'}), 400)

    file_info = uploaded_files.get(file_id)
    if not file_info or not os.path.exists(file_info['filepath']):
        return None, (jsonify({'success': False, 'error': 'PDF file not found. Please upload it again.'}), 404)

    return {'config_id': config_id, 'config': config, 'file_id': file_id,
            'pdf_path': file_info['filepath']}, None


def _run_extraction(ctx, progress_cb=None):
    """Extract, write the Excel file, clean up the PDF. Shared by the sync and async endpoints."""
    result = extract_grid_vertical(None, ctx['config'], pdf_path=ctx['pdf_path'], progress_cb=progress_cb)
    extracted_data = result['extracted_data']
    stats = result.get('stats', {})

    excel_id = str(uuid4())
    excel_path = os.path.join(app.config['OUTPUT_FOLDER'], f"{excel_id}.xlsx")
    generate_excel(extracted_data, excel_path)

    extraction_results[excel_id] = {
        'configId': ctx['config_id'],
        'excelPath': excel_path,
        'recordsExtracted': len(extracted_data),
        'created_at': datetime.now(),
        'stats': stats,
    }

    # The PDF is no longer needed once its data is extracted
    try:
        if os.path.exists(ctx['pdf_path']):
            os.remove(ctx['pdf_path'])
        uploaded_files.pop(ctx['file_id'], None)
    except Exception as e:
        logger.warning(f"Could not delete PDF file {ctx['pdf_path']}: {e}")

    return {
        'excelId': excel_id,
        'recordsExtracted': len(extracted_data),
        'extractedData': extracted_data,   # for the preview table
        'stats': stats,
    }


@app.route('/api/extract-grid', methods=['POST'])
def extract_grid():
    """
    Extract voter data and wait for the result (SYNCHRONOUS).
    Kept for scripts and small PDFs; the web page uses /api/extract-grid-async.

    Request:  { configId }
    Response: { excelId, recordsExtracted, extractedData, stats }
    """
    try:
        ctx, error = _resolve_extraction_request()
        if error:
            return error
        payload = _run_extraction(ctx)
        return jsonify({'success': True, 'status': 'completed',
                        'message': 'Extraction completed successfully', **payload})
    except Exception as e:
        logger.error(f"Extraction error: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'error': str(e), 'message': 'Extraction failed'}), 500


@app.route('/api/extract-grid-async', methods=['POST'])
def extract_grid_async():
    """
    Start extraction in the background and return at once (ASYNCHRONOUS).
    Poll /api/task-status/<taskId> for progress; the finished task's `result`
    holds { excelId, recordsExtracted, extractedData, stats }.

    Request:  { configId }
    Response: { taskId }
    """
    try:
        ctx, error = _resolve_extraction_request()
        if error:
            return error

        task_manager.cleanup_old_tasks(max_age_hours=2)
        task_id = str(uuid4())

        def extraction_task():
            def progress(done, total, message):
                percent = int(done * 95 / total) if total else 0   # last 5% = Kannada + Excel
                task_manager.update_task_progress(task_id, percent, message)
            return _run_extraction(ctx, progress_cb=progress)

        task_manager.submit_task(task_id, 'extraction', extraction_task)
        return jsonify({
            'success': True,
            'taskId': task_id,
            'message': 'Extraction started. Poll /api/task-status/<taskId> for progress.'
        })
    except Exception as e:
        logger.error(f"Async extraction submission error: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/task-status/<task_id>', methods=['GET'])
def get_task_status(task_id):
    """
    Get status of background task
    
    Response:
        - status: pending/processing/completed/failed
        - progress: 0-100
        - result: Task result (if completed)
    """
    try:
        status = task_manager.get_task_status(task_id)
        
        if not status:
            return jsonify({
                'success': False,
                'error': 'Task not found'
            }), 404
        
        return jsonify({
            'success': True,
            **status
        })
    
    except Exception as e:
        logger.error(f"Task status error: {str(e)}", exc_info=True)
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@app.route('/api/download-excel/<excel_id>', methods=['GET'])
def download_excel(excel_id):
    """
    Download Excel file
    
    Request:
        - excelId: Excel file ID (URL parameter)
    
    Response:
        - Excel file
    """
    try:
        result = extraction_results.get(excel_id)
        if not result:
            return jsonify({
                'success': False,
                'error': 'Excel file not found'
            }), 404
        
        excel_path = result['excelPath']
        if not os.path.exists(excel_path):
            return jsonify({
                'success': False,
                'error': 'Excel file not found on disk'
            }), 404
        
        # Get file size for delay calculation
        file_size = os.path.getsize(excel_path) if os.path.exists(excel_path) else 0
        # Calculate delay based on file size (minimum 5 seconds, add 1 second per 10MB)
        delay_seconds = max(5, 5 + (file_size / (10 * 1024 * 1024)))
        
        # Send file for download
        response = send_file(
            excel_path,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=f'voter_data_{excel_id}.xlsx'
        )
        
        # Delete Excel file after download completes successfully
        # Using a delayed thread to ensure the file is fully downloaded by the client
        def delete_excel_after_download():
            # Wait for download to complete (delay based on file size)
            time.sleep(delay_seconds)
            try:
                if os.path.exists(excel_path):
                    os.remove(excel_path)
                    logger.debug(f"Deleted Excel file after successful download: {excel_path}")
                    # Remove from extraction_results dictionary
                    if excel_id in extraction_results:
                        del extraction_results[excel_id]
            except Exception as e:
                logger.warning(f"Could not delete Excel file {excel_path}: {e}")
        
        # Start deletion in background thread
        deletion_thread = threading.Thread(target=delete_excel_after_download)
        deletion_thread.daemon = True
        deletion_thread.start()
        
        return response
    
    except Exception as e:
        logger.error(f"Download error: {str(e)}", exc_info=True)
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@app.route('/api/detection-results', methods=['GET'])
def get_detection_results():
    """Get detection results for debugging"""
    return jsonify({
        'uploaded_files': len(uploaded_files),
        'configurations': len(configurations),
        'extraction_results': len(extraction_results)
    })

@app.route('/test-ocr', methods=['POST'])
def test_ocr():
    """
    Test OCR functionality
    
    Request:
        - image: Image file
    
    Response:
        - success: boolean
        - text: extracted text
    """
    try:
        import pytesseract
        from PIL import Image
        import io
        
        if 'image' not in request.files:
            return jsonify({
                'success': False,
                'error': 'No image provided'
            }), 400
        
        image_file = request.files['image']
        image_bytes = image_file.read()
        image = Image.open(io.BytesIO(image_bytes))
        
        # WATERMARK REMOVAL: Push grey pixels > 160 to pure white (removes background watermarks)
        image_gray = image.convert('L')
        image_clean = image_gray.point(lambda p: 255 if p > 160 else p)
        
        # Test OCR
        text = pytesseract.image_to_string(image_clean, lang=os.getenv('OCR_LANG', 'eng'))
        
        return jsonify({
            'success': True,
            'text': text,
            'message': 'OCR test successful'
        })
    
    except Exception as e:
        logger.error(f"OCR test error: {str(e)}", exc_info=True)
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

# Serve static files (frontend)
# Calculate path: backend/python-service -> .. -> backend -> .. -> project root -> frontend
FRONTEND_PATH = os.path.abspath(os.path.join(BASE_DIR, '..', '..', 'frontend'))

@app.route('/')
def index():
    """Serve frontend index.html"""
    return send_from_directory(FRONTEND_PATH, 'index.html')

@app.route('/<path:path>')
def serve_static(path):
    """Serve static files from frontend directory (with path traversal protection)"""
    try:
        # FIXED: Prevent path traversal attacks
        safe_path = safe_join(FRONTEND_PATH, path)
        if safe_path and os.path.exists(safe_path) and os.path.isfile(safe_path):
            return send_from_directory(FRONTEND_PATH, path)
        # If file not found, serve index.html (for SPA routing)
        return send_from_directory(FRONTEND_PATH, 'index.html')
    except Exception as e:
        logger.warning(f"Attempted access to invalid path: {path}")
        return send_from_directory(FRONTEND_PATH, 'index.html')

if __name__ == '__main__':
    # FIXED: Use environment variable for debug mode (default False for production)
    DEBUG_MODE = os.getenv('DEBUG', 'False').lower() == 'true'
    
    # Get local IP address
    import socket
    hostname = socket.gethostname()
    try:
        local_ip = socket.gethostbyname(hostname)
    except:
        local_ip = "127.0.0.1"

    # Refuse to start a second copy: on Windows two servers can share one port,
    # and requests then land on either of them at random.
    try:
        with socket.create_connection(('127.0.0.1', SERVER_PORT), timeout=1):
            already_running = True
    except OSError:
        already_running = False
    if already_running:
        print(f"""
  ERROR: something is already running on port {SERVER_PORT}.
  Close the other server window first (or stop its python.exe in Task Manager),
  then start this one again. To use another port: set PORT=5001 in .env
""")
        raise SystemExit(1)

    if not os.path.isfile(os.path.join(FRONTEND_PATH, 'index.html')):
        print(f"  WARNING: frontend not found at {FRONTEND_PATH} - the web page will not load")

    # Minimal startup banner for faster loading
    print("""
--------------------------------------------------
|      Voter Extraction Service - Ready         |
--------------------------------------------------

  URL: http://localhost:{port}  |  http://{ip}:{port}
  API key required: {auth}

  [OK] Ready to process requests
    """.format(ip=local_ip, port=SERVER_PORT, auth='yes' if API_KEYS else 'no (set API_KEYS in .env to enable)'))
    
    # Suppress Flask startup messages for cleaner output
    import sys
    if not DEBUG_MODE:
        startup_log = open(os.path.join(BASE_DIR, 'flask_startup.log'), 'w')
        sys.stdout = startup_log
        sys.stderr = startup_log
    
    app.run(host=os.getenv('HOST', '0.0.0.0'), port=SERVER_PORT, debug=DEBUG_MODE, threaded=True)
