from flask import Flask, render_template, request, redirect, url_for, flash
import os
import shutil
import pandas as pd
import subprocess
import tempfile
from pymongo import MongoClient
from bson import ObjectId
import datetime
from datetime import datetime as dt
import dateutil.parser
import logging
from dotenv import load_dotenv
import numpy as np

try:
    import pyodbc
except ImportError:
    pyodbc = None

# Load environment variables
load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(name)s: %(message)s'
)
logger = logging.getLogger(__name__)

def mongo_json_default(obj):
    """Custom JSON serializer for MongoDB types"""
    if isinstance(obj, ObjectId):
        return str(obj)
    elif isinstance(obj, datetime.datetime):
        return obj.isoformat()
    elif isinstance(obj, datetime.date):
        return obj.isoformat()
    elif isinstance(obj, bytes):
        return obj.decode('utf-8')
    raise TypeError(f"Object of type {type(obj)} is not JSON serializable")

def serialize_mongo_doc(doc):
    """Recursively serialize a MongoDB document for JSON output"""
    if isinstance(doc, dict):
        return {k: serialize_mongo_doc(v) for k, v in doc.items()}
    elif isinstance(doc, list):
        return [serialize_mongo_doc(item) for item in doc]
    elif isinstance(doc, ObjectId):
        return str(doc)
    elif isinstance(doc, datetime.datetime):
        return doc.isoformat()
    elif isinstance(doc, datetime.date):
        return doc.isoformat()
    else:
        return doc

def make_json_safe(obj):
    """
    Recursively sanitize an object for JSON serialization.
    Handles ObjectId, datetime, numpy types, pandas NA/NaN, and nested structures.
    """
    # Check for None first
    if obj is None:
        return None
    
    # Handle container types before pd.isna (which returns array for containers)
    if isinstance(obj, dict):
        return {str(k): make_json_safe(v) for k, v in obj.items()}
    elif isinstance(obj, (list, tuple, set)):
        return [make_json_safe(item) for item in obj]
    elif isinstance(obj, np.ndarray):
        return [make_json_safe(v) for v in obj.tolist()]
    
    # Now safely check scalar pd.isna
    try:
        if pd.isna(obj):
            return None
    except (TypeError, ValueError):
        pass
    
    # Handle scalar types
    if isinstance(obj, ObjectId):
        return str(obj)
    elif isinstance(obj, (datetime.datetime, datetime.date, pd.Timestamp)):
        if hasattr(obj, 'isoformat'):
            return obj.isoformat()
        else:
            return str(obj)
    elif isinstance(obj, (np.integer, int)):
        return int(obj)
    elif isinstance(obj, (np.floating, float)):
        return float(obj)
    elif isinstance(obj, np.bool_):
        return bool(obj)
    elif isinstance(obj, str):
        return str(obj)
    else:
        # For any other type, try to convert to string
        try:
            return str(obj)
        except:
            return None

app = Flask(__name__)
app.config['UPLOAD_FOLDER'] = 'uploads'
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'dgdgdgkdgkdgkgd')

# MongoDB connection
MONGODB_URI = os.environ.get('MONGODB_URI', 'mongodb://localhost:27017/')
MONGODB_DB = os.environ.get('MONGODB_DB', 'document-management')
client = MongoClient(MONGODB_URI)
db = client[MONGODB_DB]

# Department name mapping for special cases
DEPARTMENT_MAPPING = {
    'الأفراد': 'RH',
    'الافراد': 'RH',  # Alternative spelling
    'USCQ': 'QT',
    'التخبير': 'OSM',  # Special case that will map to multiple departments
}

# Global caches
DEPARTMENTS_CACHE = {}  # {name: {_id, name}}
USERS_CACHE = {}  # {_id: {username, email, ...}}
UNMAPPED_DEPARTMENTS = set()  # Track departments not found in DB

def initialize_data_caches():
    """Load departments and users from MongoDB on startup"""
    global DEPARTMENTS_CACHE, USERS_CACHE
    
    # Load departments
    try:
        departments = db.departments.find({}, {'_id': 1, 'name': 1})
        for dept in departments:
            dept_name = dept.get('name', '').strip()
            if dept_name and dept.get('_id'):
                DEPARTMENTS_CACHE[dept_name.lower()] = {
                    '_id': dept['_id'],
                    'name': dept_name
                }
                logger.info(f"Loaded department: {dept_name} -> {str(dept['_id'])}")
        logger.info(f"Total departments loaded: {len(DEPARTMENTS_CACHE)}")
    except Exception as e:
        logger.warning(f"Could not load departments from database: {str(e)}")
    
    # Load users
    try:
        users = db.users.find({}, {'_id': 1, 'username': 1, 'email': 1, 'role': 1})
        for user in users:
            if user.get('_id'):
                USERS_CACHE[str(user['_id'])] = {
                    '_id': user['_id'],
                    'username': user.get('username', ''),
                    'email': user.get('email', ''),
                    'role': user.get('role', '')
                }
        logger.info(f"Total users loaded: {len(USERS_CACHE)}")
    except Exception as e:
        logger.warning(f"Could not load users from database: {str(e)}")

def get_db_status():
    """Get database status for UI display"""
    try:
        collections = db.list_collection_names()
        collection_stats = {}
        
        for coll_name in collections:
            try:
                count = db[coll_name].count_documents({})
                collection_stats[coll_name] = count
            except:
                collection_stats[coll_name] = 0
        
        # Validate required collections exist
        required_collections = ['incomingdocuments', 'outgoingdocuments', 'departments', 'users', 'documentoptions']
        missing_collections = [c for c in required_collections if c not in collections]
        
        return {
            'connected': True,
            'database': MONGODB_DB,
            'uri': MONGODB_URI.replace('mongodb://', 'mongodb://***:***@') if '@' in MONGODB_URI else MONGODB_URI,
            'collections': collection_stats,
            'total_collections': len(collections),
            'required_collections': required_collections,
            'missing_collections': missing_collections,
            'all_required_present': len(missing_collections) == 0
        }
    except Exception as e:
        logger.error(f"Error getting database status: {str(e)}")
        return {
            'connected': False,
            'database': MONGODB_DB,
            'error': str(e),
            'collections': {},
            'total_collections': 0,
            'required_collections': ['incomingdocuments', 'outgoingdocuments', 'departments', 'users', 'documentoptions'],
            'missing_collections': ['incomingdocuments', 'outgoingdocuments', 'departments', 'users', 'documentoptions'],
            'all_required_present': False
        }

def validate_incoming_document(doc, existing_serials):
    """Validate incoming document schema before insertion"""
    errors = []
    warnings = []
    
    # Required fields with type checks
    if not isinstance(doc.get('serialNumber'), int):
        errors.append(f"serialNumber must be int, got {type(doc.get('serialNumber'))}")
    
    if not isinstance(doc.get('year'), int):
        errors.append(f"year must be int, got {type(doc.get('year'))}")
    
    if not isinstance(doc.get('arrivalDate'), datetime.datetime):
        errors.append(f"arrivalDate must be datetime, got {type(doc.get('arrivalDate'))}")
    
    if not isinstance(doc.get('correspondenceNumber'), str) or not doc.get('correspondenceNumber'):
        errors.append("correspondenceNumber must be non-empty string")
    
    if not isinstance(doc.get('correspondenceDate'), datetime.datetime):
        errors.append(f"correspondenceDate must be datetime, got {type(doc.get('correspondenceDate'))}")
    
    if not isinstance(doc.get('subject'), str) or not doc.get('subject'):
        errors.append("subject must be non-empty string")
    
    # assignedTo validation
    assigned_to = doc.get('assignedTo', [])
    if not isinstance(assigned_to, list):
        errors.append(f"assignedTo must be list, got {type(assigned_to)}")
    else:
        for idx, dept in enumerate(assigned_to):
            if not isinstance(dept, dict):
                errors.append(f"assignedTo[{idx}] must be dict, got {type(dept)}")
            else:
                if 'id' not in dept or not isinstance(dept['id'], ObjectId):
                    errors.append(f"assignedTo[{idx}].id must be ObjectId")
                if 'name' not in dept or not isinstance(dept['name'], str):
                    errors.append(f"assignedTo[{idx}].name must be string")
    
    # Optional field validations
    if doc.get('currentVersion') is not None and not isinstance(doc.get('currentVersion'), int):
        errors.append(f"currentVersion must be int, got {type(doc.get('currentVersion'))}")
    
    if doc.get('currentVersion') is not None and doc.get('currentVersion') < 1:
        errors.append("currentVersion must be >= 1")
    
    if not isinstance(doc.get('versions'), list):
        errors.append(f"versions must be list, got {type(doc.get('versions'))}")
    
    # ocrStatus enum validation
    ocr_status = doc.get('ocrStatus')
    if ocr_status is not None and ocr_status not in ['pending', 'processing', 'completed', 'failed']:
        errors.append(f"ocrStatus must be one of: pending, processing, completed, failed. Got: {ocr_status}")
    
    # Boolean validations
    if not isinstance(doc.get('isDeleted'), bool):
        errors.append(f"isDeleted must be bool, got {type(doc.get('isDeleted'))}")
    
    if not isinstance(doc.get('isIndexed'), bool):
        errors.append(f"isIndexed must be bool, got {type(doc.get('isIndexed'))}")
    
    if not isinstance(doc.get('indexAttempts'), int):
        errors.append(f"indexAttempts must be int, got {type(doc.get('indexAttempts'))}")
    
    if doc.get('indexAttempts') < 0:
        errors.append("indexAttempts must be >= 0")
    
    if not isinstance(doc.get('createdAt'), datetime.datetime):
        errors.append(f"createdAt must be datetime, got {type(doc.get('createdAt'))}")
    
    # Check for duplicate serialNumber + year
    serial_year_key = (doc.get('serialNumber'), doc.get('year'))
    if serial_year_key in existing_serials:
        warnings.append(f"Duplicate (serialNumber, year): {serial_year_key}")
    
    return {
        'valid': len(errors) == 0,
        'errors': errors,
        'warnings': warnings
    }

def validate_outgoing_document(doc, existing_serials):
    """Validate outgoing document schema before insertion"""
    errors = []
    warnings = []
    
    # Required fields with type checks
    if not isinstance(doc.get('serialNumber'), int):
        errors.append(f"serialNumber must be int, got {type(doc.get('serialNumber'))}")
    
    if not isinstance(doc.get('year'), int):
        errors.append(f"year must be int, got {type(doc.get('year'))}")
    
    if not isinstance(doc.get('issueDate'), datetime.datetime):
        errors.append(f"issueDate must be datetime, got {type(doc.get('issueDate'))}")
    
    if not isinstance(doc.get('subject'), str) or not doc.get('subject'):
        errors.append("subject must be non-empty string")
    
    # source validation
    source = doc.get('source')
    if not isinstance(source, dict):
        errors.append(f"source must be dict, got {type(source)}")
    else:
        if 'id' in source and source['id'] is not None and not isinstance(source['id'], ObjectId):
            errors.append(f"source.id must be ObjectId or null, got {type(source['id'])}")
        if 'name' not in source or not isinstance(source['name'], str):
            errors.append(f"source.name must be string")
    
    # assignedTo validation (list of strings)
    assigned_to = doc.get('assignedTo', [])
    if not isinstance(assigned_to, list):
        errors.append(f"assignedTo must be list, got {type(assigned_to)}")
    else:
        for idx, item in enumerate(assigned_to):
            if not isinstance(item, str):
                errors.append(f"assignedTo[{idx}] must be string, got {type(item)}")
    
    # pourInfo validation (list of strings)
    pour_info = doc.get('pourInfo', [])
    if not isinstance(pour_info, list):
        errors.append(f"pourInfo must be list, got {type(pour_info)}")
    else:
        for idx, item in enumerate(pour_info):
            if not isinstance(item, str):
                errors.append(f"pourInfo[{idx}] must be string, got {type(item)}")
    
    # Optional field validations
    if doc.get('currentVersion') is not None and not isinstance(doc.get('currentVersion'), int):
        errors.append(f"currentVersion must be int, got {type(doc.get('currentVersion'))}")
    
    if doc.get('currentVersion') is not None and doc.get('currentVersion') < 1:
        errors.append("currentVersion must be >= 1")
    
    if not isinstance(doc.get('versions'), list):
        errors.append(f"versions must be list, got {type(doc.get('versions'))}")
    
    # reference validation
    reference = doc.get('reference')
    if reference is not None and not isinstance(reference, ObjectId):
        errors.append(f"reference must be ObjectId or null, got {type(reference)}")
    
    # Boolean validations
    if not isinstance(doc.get('isDeleted'), bool):
        errors.append(f"isDeleted must be bool, got {type(doc.get('isDeleted'))}")
    
    if not isinstance(doc.get('isIndexed'), bool):
        errors.append(f"isIndexed must be bool, got {type(doc.get('isIndexed'))}")
    
    if not isinstance(doc.get('indexAttempts'), int):
        errors.append(f"indexAttempts must be int, got {type(doc.get('indexAttempts'))}")
    
    if doc.get('indexAttempts') < 0:
        errors.append("indexAttempts must be >= 0")
    
    if not isinstance(doc.get('createdAt'), datetime.datetime):
        errors.append(f"createdAt must be datetime, got {type(doc.get('createdAt'))}")
    
    # Check for duplicate serialNumber + year
    serial_year_key = (doc.get('serialNumber'), doc.get('year'))
    if serial_year_key in existing_serials:
        warnings.append(f"Duplicate (serialNumber, year): {serial_year_key}")
    
    return {
        'valid': len(errors) == 0,
        'errors': errors,
        'warnings': warnings
    }

def get_documentoptions_schema():
    """Inspect documentoptions collection to determine schema"""
    try:
        sample = db.documentoptions.find_one()
        if sample:
            # Return the schema based on the sample document
            return {
                'sample': serialize_mongo_doc(sample),
                'fields': list(sample.keys())
            }
        else:
            # Default schema if collection is empty
            return {
                'sample': None,
                'fields': ['name', 'label', 'value', 'type', 'category', 'createdAt']
            }
    except Exception as e:
        logger.warning(f"Could not inspect documentoptions schema: {str(e)}")
        return {
            'sample': None,
            'fields': ['name', 'label', 'value', 'type', 'category', 'createdAt']
        }

def transform_type_fichier_record(record, existing_options):
    """Transform type_fichier record to documentoptions format"""
    # Try to identify the column containing the document type name
    # Common column names: type, name, label, designation, libelle, description
    type_columns = ['type', 'name', 'label', 'designation', 'libelle', 'description', 'type_fichier']
    
    option_name = None
    for col in type_columns:
        if col in record and pd.notna(record[col]):
            option_name = str(record[col]).strip()
            if option_name:
                break
    
    if not option_name:
        # Use the first non-empty string column as fallback
        for col in record.keys():
            val = record.get(col)
            if pd.notna(val) and isinstance(val, str) and val.strip():
                option_name = val.strip()
                break
    
    if not option_name:
        return None
    
    # Check for duplicates (case-insensitive)
    option_name_lower = option_name.lower()
    if option_name_lower in existing_options:
        return None
    
    # Add to existing options to prevent duplicates within batch
    existing_options.add(option_name_lower)
    
    # Build document based on inspected schema or default
    return {
        '_id': ObjectId(),
        'name': option_name,
        'label': option_name,
        'value': option_name.lower().replace(' ', '_'),
        'type': 'document_type',
        'category': 'file_type',
        'createdAt': datetime.datetime.now()
    }

def validate_documentoptions_document(doc, existing_names):
    """Validate documentoptions document before insertion"""
    errors = []
    
    # Required fields
    if not isinstance(doc.get('name'), str) or not doc.get('name'):
        errors.append("name must be non-empty string")
    
    if not isinstance(doc.get('label'), str) or not doc.get('label'):
        errors.append("label must be non-empty string")
    
    if not isinstance(doc.get('value'), str) or not doc.get('value'):
        errors.append("value must be non-empty string")
    
    # Optional fields
    if doc.get('type') is not None and not isinstance(doc.get('type'), str):
        errors.append(f"type must be string, got {type(doc.get('type'))}")
    
    if doc.get('category') is not None and not isinstance(doc.get('category'), str):
        errors.append(f"category must be string, got {type(doc.get('category'))}")
    
    if not isinstance(doc.get('createdAt'), datetime.datetime):
        errors.append(f"createdAt must be datetime, got {type(doc.get('createdAt'))}")
    
    # Check for duplicate name (case-insensitive)
    if doc.get('name') and doc['name'].lower() in existing_names:
        errors.append(f"Duplicate name: {doc['name']}")
    
    return {
        'valid': len(errors) == 0,
        'errors': errors,
        'warnings': []
    }

def validate_and_filter_documents(documents, collection_name):
    """Validate all documents and return valid ones with validation summary"""
    valid_docs = []
    validation_summary = {
        'total': len(documents),
        'valid': 0,
        'invalid': 0,
        'errors_by_field': {},
        'all_errors': [],
        'warnings': []
    }
    
    # Get existing data for duplicate checking
    existing_serials = set()
    existing_names = set()
    
    try:
        if collection_name == 'incomingdocuments' or collection_name == 'outgoingdocuments':
            existing = db[collection_name].find({}, {'serialNumber': 1, 'year': 1})
            for doc in existing:
                existing_serials.add((doc.get('serialNumber'), doc.get('year')))
        elif collection_name == 'documentoptions':
            existing = db[collection_name].find({}, {'name': 1})
            for doc in existing:
                if doc.get('name'):
                    existing_names.add(doc['name'].lower())
    except Exception as e:
        logger.warning(f"Could not fetch existing data: {str(e)}")
    
    for idx, doc in enumerate(documents):
        if collection_name == 'incomingdocuments':
            result = validate_incoming_document(doc, existing_serials)
        elif collection_name == 'outgoingdocuments':
            result = validate_outgoing_document(doc, existing_serials)
        elif collection_name == 'documentoptions':
            result = validate_documentoptions_document(doc, existing_names)
        else:
            result = {'valid': True, 'errors': [], 'warnings': []}
        
        if result['valid']:
            valid_docs.append(doc)
            validation_summary['valid'] += 1
            # Add to existing to catch duplicates within the batch
            if collection_name == 'incomingdocuments' or collection_name == 'outgoingdocuments':
                existing_serials.add((doc.get('serialNumber'), doc.get('year')))
            elif collection_name == 'documentoptions':
                if doc.get('name'):
                    existing_names.add(doc['name'].lower())
        else:
            validation_summary['invalid'] += 1
            validation_summary['all_errors'].extend([f"Row {idx}: {err}" for err in result['errors']])
            # Categorize errors by field
            for error in result['errors']:
                field = error.split()[0] if error else 'unknown'
                if field not in validation_summary['errors_by_field']:
                    validation_summary['errors_by_field'][field] = 0
                validation_summary['errors_by_field'][field] += 1
        
        validation_summary['warnings'].extend(result['warnings'])
    
    return valid_docs, validation_summary

def verify_insertion(collection_name, inserted_count):
    """Verify inserted documents by querying back from MongoDB"""
    try:
        # Get the last inserted document
        last_doc = db[collection_name].find_one(sort=[('_id', -1)])
        
        if not last_doc:
            return {
                'success': False,
                'error': 'No documents found after insertion'
            }
        
        # Verify BSON types based on collection
        if collection_name == 'documentoptions':
            type_verification = {
                '_id': isinstance(last_doc.get('_id'), ObjectId),
                'name': isinstance(last_doc.get('name'), str),
                'label': isinstance(last_doc.get('label'), str),
                'value': isinstance(last_doc.get('value'), str),
                'createdAt': isinstance(last_doc.get('createdAt'), datetime.datetime),
            }
            # Optional fields
            if last_doc.get('type') is not None:
                type_verification['type'] = isinstance(last_doc.get('type'), str)
            if last_doc.get('category') is not None:
                type_verification['category'] = isinstance(last_doc.get('category'), str)
        else:
            type_verification = {
                '_id': isinstance(last_doc.get('_id'), ObjectId),
                'serialNumber': isinstance(last_doc.get('serialNumber'), int),
                'year': isinstance(last_doc.get('year'), int),
                'arrivalDate' if collection_name == 'incomingdocuments' else 'issueDate': isinstance(
                    last_doc.get('arrivalDate') if collection_name == 'incomingdocuments' else last_doc.get('issueDate'),
                    datetime.datetime
                ),
                'subject': isinstance(last_doc.get('subject'), str),
                'isDeleted': isinstance(last_doc.get('isDeleted'), bool),
                'isIndexed': isinstance(last_doc.get('isIndexed'), bool),
                'indexAttempts': isinstance(last_doc.get('indexAttempts'), int),
                'createdAt': isinstance(last_doc.get('createdAt'), datetime.datetime),
            }
            
            # Collection-specific type checks
            if collection_name == 'incomingdocuments':
                type_verification['correspondenceDate'] = isinstance(last_doc.get('correspondenceDate'), datetime.datetime)
                type_verification['assignedTo'] = isinstance(last_doc.get('assignedTo'), list)
                type_verification['versions'] = isinstance(last_doc.get('versions'), list)
            else:
                type_verification['source'] = isinstance(last_doc.get('source'), dict)
                type_verification['assignedTo'] = isinstance(last_doc.get('assignedTo'), list)
                type_verification['pourInfo'] = isinstance(last_doc.get('pourInfo'), list)
        
        all_types_valid = all(type_verification.values())
        
        return {
            'success': True,
            'inserted_count': inserted_count,
            'sample_document_id': str(last_doc['_id']),
            'type_verification': type_verification,
            'all_types_valid': all_types_valid
        }
    except Exception as e:
        logger.error(f"Error verifying insertion: {str(e)}")
        return {
            'success': False,
            'error': str(e)
        }

def _get_windows_access_conn(filepath):
    if pyodbc is None:
        raise Exception("pyodbc is not installed. Run: pip install pyodbc")
    drivers = [d for d in pyodbc.drivers() if 'Access' in d]
    if not drivers:
        raise Exception(
            "Microsoft Access ODBC driver not found. "
            "Install Microsoft Access Database Engine 2016 Redistributable (64-bit)."
        )
    conn_str = f"DRIVER={{{drivers[0]}}};DBQ={os.path.abspath(filepath)};"
    return pyodbc.connect(conn_str)

@app.route('/', methods=['GET', 'POST'])
def index():
    db_status = get_db_status()
    safe_db_status = make_json_safe(db_status)
    
    if request.method == 'POST':
        if 'file' not in request.files:
            flash('No file selected')
            return redirect(url_for('index'))
        
        file = request.files['file']
        if file.filename == '':
            flash('No file selected')
            return redirect(url_for('index'))
        
        if not os.path.exists(app.config['UPLOAD_FOLDER']):
            os.makedirs(app.config['UPLOAD_FOLDER'])
        
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], file.filename)
        file.save(filepath)
        
        if not (filepath.lower().endswith('.mdb') or filepath.lower().endswith('.accdb')):
            os.remove(filepath)
            flash('Only Microsoft Access files (.mdb, .accdb) are supported')
            return redirect(url_for('index'))
        
        try:
            tables = get_access_tables(filepath)
            if not tables:
                flash('No tables found in the database')
                return redirect(url_for('index'))
            return redirect(url_for('tables', filename=file.filename))
        except Exception as e:
            flash(f'Error reading database: {str(e)}')
            return redirect(url_for('index'))
    
    return render_template('index.html', db_status=safe_db_status)

@app.route('/tables/<filename>')
def tables(filename):
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
    db_status = get_db_status()
    safe_db_status = make_json_safe(db_status)
    try:
        tables = get_access_tables(filepath)
        if not tables:
            flash('No tables found in the database')
            return redirect(url_for('index'))
        return render_template('tables.html', tables=tables, filename=filename, db_status=safe_db_status)
    except Exception as e:
        flash(f'Error reading database: {str(e)}')
        return redirect(url_for('index'))

def get_access_tables(filepath):
    if os.name == 'nt' and not shutil.which('mdb-tables'):
        try:
            with _get_windows_access_conn(filepath) as conn:
                cursor = conn.cursor()
                return [row.table_name for row in cursor.tables(tableType='TABLE')]
        except Exception as e:
            raise Exception(f"Error getting tables: {str(e)}")

    try:
        result = subprocess.run(
            ['mdb-tables', '-1', filepath],
            capture_output=True, text=True, check=True
        )
        return [t.strip() for t in result.stdout.split('\n') if t.strip()]
    except subprocess.CalledProcessError as e:
        raise Exception(f"mdb-tools error: {e.stderr}")
    except Exception as e:
        raise Exception(f"Error getting tables: {str(e)}")

def export_access_table(filepath, table_name):
    if os.name == 'nt' and not shutil.which('mdb-export'):
        try:
            with _get_windows_access_conn(filepath) as conn:
                return pd.read_sql(f"SELECT * FROM [{table_name}]", conn)
        except Exception as e:
            raise Exception(f"Error exporting table: {str(e)}")

    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode='w+', suffix='.csv', delete=False) as temp_file:
            temp_path = temp_file.name
        
        cmd = ['mdb-export', filepath, table_name]
        with open(temp_path, 'w', encoding='utf-8') as f:
            subprocess.run(cmd, stdout=f, stderr=subprocess.PIPE, text=True, check=True)
        
        df = pd.read_csv(temp_path)
        return df
    except subprocess.CalledProcessError as e:
        raise Exception(f"mdb-export failed: {e.stderr}")
    except Exception as e:
        raise Exception(f"Error exporting table: {str(e)}")
    finally:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)

@app.route('/preview/<filename>/<table_name>')
def preview_table(filename, table_name):
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
    db_status = get_db_status()
    
    # Check if required collections exist
    if not db_status['all_required_present']:
        flash(f"Missing required collections: {', '.join(db_status['missing_collections'])}")
        return redirect(url_for('index'))
    
    # Get user selections from query params
    created_by_user_id = request.args.get('created_by')
    responsible_user_id = request.args.get('responsible_user')
    
    # Convert to ObjectId if provided
    if created_by_user_id:
        try:
            created_by_user_id = ObjectId(created_by_user_id)
        except:
            created_by_user_id = None
    
    if responsible_user_id:
        try:
            responsible_user_id = ObjectId(responsible_user_id)
        except:
            responsible_user_id = None
    
    # Clear unmapped departments tracking for this preview
    UNMAPPED_DEPARTMENTS.clear()
    
    try:
        df = export_access_table(filepath, table_name)
        
        # Determine collection and transform function based on table name
        if 'inpo' in table_name.lower():
            collection_name = 'incomingdocuments'
            transform_func = lambda row: transform_incoming_record(row, created_by_user_id, responsible_user_id)
        elif 'expo' in table_name.lower():
            collection_name = 'outgoingdocuments'
            transform_func = lambda row: transform_outgoing_record(row, created_by_user_id)
        elif 'type_fichier' in table_name.lower() or 'type' in table_name.lower():
            collection_name = 'documentoptions'
            # Get existing document options to skip duplicates
            existing_options = set()
            try:
                existing = db.documentoptions.find({}, {'name': 1})
                for doc in existing:
                    if doc.get('name'):
                        existing_options.add(doc['name'].lower())
            except Exception as e:
                logger.warning(f"Could not fetch existing document options: {str(e)}")
            transform_func = lambda row: transform_type_fichier_record(row, existing_options)
        else:
            flash(f"Table '{table_name}' doesn't match expected patterns (inpo/expo/type_fichier)")
            return redirect(url_for('index'))
        
        # Get column names
        columns = df.columns.tolist()
        
        # Get documentoptions schema if applicable
        docoptions_schema = None
        if collection_name == 'documentoptions':
            docoptions_schema = get_documentoptions_schema()
        
        # Prepare preview data - only transform first 10 rows for preview
        raw_preview = df.head(15).to_dict('records')
        preview_df = df.head(10)
        transformed_preview = []
        
        for _, row in preview_df.iterrows():
            try:
                transformed = transform_func(row)
                if transformed:  # Skip None (duplicates)
                    # Convert ObjectId and datetime to strings for JSON serialization
                    serialized_doc = {}
                    for key, value in transformed.items():
                        if isinstance(value, ObjectId):
                            serialized_doc[key] = str(value)
                        elif isinstance(value, datetime.datetime):
                            serialized_doc[key] = value.isoformat()
                        elif isinstance(value, list):
                            serialized_doc[key] = [
                                str(v) if isinstance(v, ObjectId) else 
                                v.isoformat() if isinstance(v, datetime.datetime) else v
                                for v in value
                            ]
                        elif isinstance(value, dict):
                            serialized_dict = {}
                            for dk, dv in value.items():
                                if isinstance(dv, ObjectId):
                                    serialized_dict[dk] = str(dv)
                                elif isinstance(dv, datetime.datetime):
                                    serialized_dict[dk] = dv.isoformat()
                                else:
                                    serialized_dict[dk] = dv
                            serialized_doc[key] = serialized_dict
                        else:
                            serialized_doc[key] = value
                    transformed_preview.append(serialized_doc)
            except Exception as e:
                logger.warning(f"Error transforming row for preview: {str(e)}")
                continue
        
        # Validate a sample of transformed documents
        sample_transformed = [transform_func(row) for _, row in df.head(50).iterrows()]
        sample_transformed = [doc for doc in sample_transformed if doc is not None]  # Filter out None
        valid_sample, validation_summary = validate_and_filter_documents(sample_transformed, collection_name)
        
        # Serialize departments and users for JSON compatibility
        serialized_departments = {
            name: serialize_mongo_doc(dept_data) 
            for name, dept_data in DEPARTMENTS_CACHE.items()
        }
        serialized_users = {
            user_id: serialize_mongo_doc(user_data) 
            for user_id, user_data in USERS_CACHE.items()
        }
        
        # Sanitize all data for JSON serialization
        safe_raw_preview = make_json_safe(raw_preview)
        safe_transformed_preview = make_json_safe(transformed_preview)
        safe_validation_summary = make_json_safe(validation_summary)
        safe_docoptions_schema = make_json_safe(docoptions_schema)
        safe_db_status = make_json_safe(db_status)
        safe_serialized_departments = make_json_safe(serialized_departments)
        safe_serialized_users = make_json_safe(serialized_users)
        safe_unmapped_departments = make_json_safe(list(UNMAPPED_DEPARTMENTS))
        
        return render_template('preview.html',
                             filename=filename,
                             table_name=table_name,
                             collection_name=collection_name,
                             total_rows=len(df),
                             columns=columns,
                             raw_preview=safe_raw_preview,
                             transformed_preview=safe_transformed_preview,
                             db_status=safe_db_status,
                             users=safe_serialized_users,
                             departments=safe_serialized_departments,
                             unmapped_departments=safe_unmapped_departments,
                             selected_created_by=str(created_by_user_id) if created_by_user_id else None,
                             selected_responsible_user=str(responsible_user_id) if responsible_user_id else None,
                             validation_summary=safe_validation_summary,
                             docoptions_schema=safe_docoptions_schema)
    except Exception as e:
        logger.exception("Preview failed")
        flash(f"Error previewing table: {str(e)}")
        return redirect(url_for('index'))

@app.route('/convert/<filename>/<table_name>', methods=['POST'])
def convert_table(filename, table_name):
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
    
    # Check database status
    db_status = get_db_status()
    if not db_status['all_required_present']:
        flash(f"Missing required collections: {', '.join(db_status['missing_collections'])}")
        return redirect(url_for('index'))
    
    # Get user selections from form
    created_by_user_id = request.form.get('created_by')
    responsible_user_id = request.form.get('responsible_user')
    
    # Convert to ObjectId if provided
    if created_by_user_id:
        try:
            created_by_user_id = ObjectId(created_by_user_id)
        except:
            created_by_user_id = None
    
    if responsible_user_id:
        try:
            responsible_user_id = ObjectId(responsible_user_id)
        except:
            responsible_user_id = None
    
    try:
        df = export_access_table(filepath, table_name)
        
        # Determine collection and transform function based on table name
        if 'inpo' in table_name.lower():
            collection_name = 'incomingdocuments'
            transformed = [transform_incoming_record(row, created_by_user_id, responsible_user_id) for _, row in df.iterrows()]
        elif 'expo' in table_name.lower():
            collection_name = 'outgoingdocuments'
            transformed = [transform_outgoing_record(row, created_by_user_id) for _, row in df.iterrows()]
        elif 'type_fichier' in table_name.lower() or 'type' in table_name.lower():
            collection_name = 'documentoptions'
            # Get existing document options to skip duplicates
            existing_options = set()
            try:
                existing = db.documentoptions.find({}, {'name': 1})
                for doc in existing:
                    if doc.get('name'):
                        existing_options.add(doc['name'].lower())
            except Exception as e:
                logger.warning(f"Could not fetch existing document options: {str(e)}")
            transformed = [transform_type_fichier_record(row, existing_options) for _, row in df.iterrows()]
            transformed = [doc for doc in transformed if doc is not None]  # Filter out None (duplicates)
        else:
            flash(f"Table '{table_name}' doesn't match expected patterns (inpo/expo/type_fichier)")
            return redirect(url_for('index'))
        
        if not transformed:
            flash(f"No valid records found in '{table_name}'")
            return redirect(url_for('index'))
        
        # Validate all documents before insertion
        valid_docs, validation_summary = validate_and_filter_documents(transformed, collection_name)
        
        if validation_summary['invalid'] > 0:
            logger.warning(f"Validation found {validation_summary['invalid']} invalid documents out of {validation_summary['total']}")
            for error in validation_summary['all_errors'][:10]:  # Log first 10 errors
                logger.warning(f"  {error}")
        
        if not valid_docs:
            flash(f"No valid documents after validation. {validation_summary['invalid']} documents had errors.")
            return redirect(url_for('index'))
        
        # Insert valid documents
        result = db[collection_name].insert_many(valid_docs)
        inserted_count = len(result.inserted_ids)
        
        # Verify insertion
        verification = verify_insertion(collection_name, inserted_count)
        
        if verification['success']:
            if verification['all_types_valid']:
                flash(f"Successfully converted {inserted_count} records from '{table_name}' to '{collection_name}'. Verified: All BSON types match schema.")
            else:
                flash(f"Successfully converted {inserted_count} records from '{table_name}' to '{collection_name}'. Warning: Some BSON types may not match schema. Check logs for details.")
                logger.warning(f"Type verification failed: {verification['type_verification']}")
        else:
            flash(f"Successfully converted {inserted_count} records, but verification failed: {verification.get('error', 'Unknown error')}")
            logger.error(f"Verification failed: {verification}")
        
        # Add validation summary to flash message
        if validation_summary['invalid'] > 0:
            flash(f"Validation: {validation_summary['valid']} valid, {validation_summary['invalid']} invalid documents skipped.")
        
        return redirect(url_for('index'))
    except Exception as e:
        flash(f"Error converting table: {str(e)}")
        logger.error(f"Error converting table: {str(e)}", exc_info=True)
        return redirect(url_for('index'))

def parse_date_exact(date_value):
    """Parse dates exactly as they appear in Access"""
    if pd.isna(date_value) or date_value in [None, '']:
        return None
    
    try:
        # Handle string dates
        if isinstance(date_value, str):
            try:
                return dateutil.parser.parse(date_value)
            except ValueError:
                try:
                    return dt.strptime(date_value, '%Y-%m-%d %H:%M:%S.%f')
                except ValueError:
                    try:
                        return dt.strptime(date_value, '%Y-%m-%d %H:%M:%S')
                    except ValueError:
                        try:
                            return dt.strptime(date_value, '%Y-%m-%d')
                        except ValueError:
                            try:
                                return dt.strptime(date_value, '%m/%d/%Y %H:%M:%S')
                            except ValueError:
                                return None
        # Handle datetime objects directly
        elif isinstance(date_value, dt):
            return date_value
        elif isinstance(date_value, datetime.date):
            return dt.combine(date_value, dt.min.time())
        return None
    except Exception as e:
        print(f"Error parsing date {date_value}: {str(e)}")
        return None

def get_department_object(dept_name):
    """Convert department name to the proper MongoDB object format using dynamic cache"""
    if pd.isna(dept_name) or dept_name in [None, '']:
        return None
    
    # Normalize the department name
    dept_name = str(dept_name).strip()
    
    # Check if this is a special case that needs mapping
    mapped_name = DEPARTMENT_MAPPING.get(dept_name, dept_name)
    
    # Try case-insensitive lookup in cache
    dept_name_lower = mapped_name.lower()
    
    if dept_name_lower in DEPARTMENTS_CACHE:
        dept_data = DEPARTMENTS_CACHE[dept_name_lower]
        return {
            'id': dept_data['_id'],
            'name': dept_data['name'],
            '_id': ObjectId()
        }
    
    # Try to look up dynamically from database with case-insensitive search
    try:
        dept = db.departments.find_one({'name': {'$regex': f'^{mapped_name}$', '$options': 'i'}})
        if dept:
            # Cache the result for future use
            dept_name_found = dept.get('name', '').strip()
            DEPARTMENTS_CACHE[dept_name_found.lower()] = {
                '_id': dept['_id'],
                'name': dept_name_found
            }
            logger.info(f"Dynamically loaded department: {mapped_name} -> {dept_name_found} ({str(dept['_id'])})")
            return {
                'id': dept['_id'],
                'name': dept_name_found,
                '_id': ObjectId()
            }
    except Exception as e:
        logger.warning(f"Error looking up department '{mapped_name}' in database: {str(e)}")
    
    # Track unmapped department for UI display
    UNMAPPED_DEPARTMENTS.add(mapped_name)
    logger.warning(f"Department '{dept_name}' (mapped to '{mapped_name}') not found in departments collection")
    return None

def transform_incoming_record(record, created_by_user_id=None, responsible_user_id=None):
    """Transform incoming document with departments from dir_in2"""
    # Handle dates with exact preservation
    arrival_date = parse_date_exact(record.get('date_recue_in'))
    correspondence_date = parse_date_exact(record.get('date_trans_in'))
    
    # Handle departments for assignedTo from dir_in2
    assigned_to = []
    
    if 'dir_in2' in record and pd.notna(record['dir_in2']):
        # Clean and split the department string
        dept_string = str(record['dir_in2']).strip()
        
        # Handle different delimiter cases
        if '#' in dept_string:
            dept_names = [d.strip() for d in dept_string.split('#') if d.strip()]
        elif ',' in dept_string:
            dept_names = [d.strip() for d in dept_string.split(',') if d.strip()]
        elif ';' in dept_string:
            dept_names = [d.strip() for d in dept_string.split(';') if d.strip()]
        else:
            dept_names = [dept_string]
        
        # Special handling for التخبير (OSM) - add all active departments
        if 'التخبير' in dept_names:
            # Add all departments from cache (all loaded from db.departments)
            for dept_name, dept_data in DEPARTMENTS_CACHE.items():
                assigned_to.append({
                    'id': dept_data['_id'],
                    'name': dept_data['name'],
                    '_id': ObjectId()
                })
            logger.info(f"التخبير mapped to all {len(DEPARTMENTS_CACHE)} departments")
        else:
            # Normal department handling
            for dept_name in dept_names:
                dept_obj = get_department_object(dept_name)
                if dept_obj:
                    assigned_to.append(dept_obj)

    # Handle activity from modifier_in
    activity = str(record.get('modifier_in', '')).strip()
    if activity in ['', ' ']:
        activity = None

    # Use provided user IDs or fallback to first admin user
    if not created_by_user_id and USERS_CACHE:
        # Try to find an admin user
        for user_id, user_data in USERS_CACHE.items():
            if user_data.get('role') in ['admin', 'director', 'Admin', 'Director']:
                created_by_user_id = ObjectId(user_id)
                break
        if not created_by_user_id:
            # Fallback to first user
            first_user_id = list(USERS_CACHE.keys())[0]
            created_by_user_id = ObjectId(first_user_id)
    
    if not responsible_user_id and USERS_CACHE:
        # Try to find an admin user
        for user_id, user_data in USERS_CACHE.items():
            if user_data.get('role') in ['admin', 'director', 'Admin', 'Director']:
                responsible_user_id = ObjectId(user_id)
                break
        if not responsible_user_id:
            # Fallback to first user
            first_user_id = list(USERS_CACHE.keys())[0]
            responsible_user_id = ObjectId(first_user_id)

    return {
        '_id': ObjectId(),
        'serialNumber': int(record.get('id_inpo', 0)),
        'year': arrival_date.year if arrival_date else datetime.datetime.now().year,
        'arrivalDate': arrival_date if arrival_date else datetime.datetime.now(),
        'correspondenceNumber': str(record.get('num_trans_in', '')),
        'correspondenceDate': correspondence_date if correspondence_date else datetime.datetime.now(),
        'typeDocument': str(record.get('type2', '')),
        'activity': activity,
        'dateActivity': None,
        'source': str(record.get('dir_ext2', '')),
        'subject': str(record.get('sujet_in', '')),
        'scannedDocument': f"courrier/{arrival_date.year if arrival_date else datetime.datetime.now().year}/Incoming-Doc/{record.get('id_inpo', 0)}.pdf",
        'currentVersion': 1,
        'versions': [],
        'ocrText': None,
        'ocrStatus': None,
        'ocrError': None,
        'assignedTo': assigned_to,
        'answer': None,
        'responsibleUser': responsible_user_id,
        'folder': None,
        'createdBy': created_by_user_id,
        'isDeleted': False,
        'deletedAt': None,
        'deletedBy': None,
        'isIndexed': False,
        'indexError': None,
        'lastIndexAttempt': None,
        'indexAttempts': 0,
        'createdAt': datetime.datetime.now()
    }

def transform_outgoing_record(record, created_by_user_id=None):
    """Transform outgoing document with proper department mapping from dir_ext"""
    # Handle dates with exact preservation
    issue_date = parse_date_exact(record.get('date_trans_ex'))
    
    # Handle source department (must be from departments collection) - use case-insensitive lookup
    source_dept_name = str(record.get('dir_int', '')).strip()
    source_dept = None
    if source_dept_name:
        source_dept = db.departments.find_one({'name': {'$regex': f'^{source_dept_name}$', '$options': 'i'}})
    
    # Fallback to first available department if source not found
    if not source_dept and DEPARTMENTS_CACHE:
        first_dept_name = list(DEPARTMENTS_CACHE.keys())[0]
        first_dept_data = DEPARTMENTS_CACHE[first_dept_name]
        source_dept = {'_id': first_dept_data['_id'], 'name': first_dept_data['name']}
        logger.info(f"Using fallback department: {first_dept_data['name']}")
    
    # Handle assigned recipients from dir_ext (now just strings, not ObjectIds)
    assigned_to = []
    if 'dir_ext' in record and pd.notna(record['dir_ext']):
        assigned_to = [d.strip() for d in str(record['dir_ext']).split('#') if d.strip()]
    
    # Handle pourInfo field (split from pour_info or pourInfo if present)
    pour_info = []
    pour_info_field = record.get('pour_info') or record.get('pourInfo')
    if pd.notna(pour_info_field):
        pour_info = [d.strip() for d in str(pour_info_field).split('#') if d.strip()]

    # Use provided user ID or fallback to first admin user
    if not created_by_user_id and USERS_CACHE:
        # Try to find an admin user
        for user_id, user_data in USERS_CACHE.items():
            if user_data.get('role') in ['admin', 'director', 'Admin', 'Director']:
                created_by_user_id = ObjectId(user_id)
                break
        if not created_by_user_id:
            # Fallback to first user
            first_user_id = list(USERS_CACHE.keys())[0]
            created_by_user_id = ObjectId(first_user_id)

    return {
        '_id': ObjectId(),
        'serialNumber': int(record.get('id_expo', 0)),
        'year': issue_date.year if issue_date else datetime.datetime.now().year,
        'issueDate': issue_date if issue_date else datetime.datetime.now(),
        'typeDocument': str(record.get('type_ex', '')),
        'source': {
            'id': source_dept['_id'] if source_dept else None,
            'name': source_dept['name'] if source_dept else (source_dept_name or "Unknown")
        },
        'assignedTo': assigned_to,
        'pourInfo': pour_info,
        'subject': str(record.get('sujet_ex', '')),
        'ocrText': None,
        'ocrStatus': None,
        'ocrError': None,
        'scannedDocument': f"courrier/{issue_date.year if issue_date else datetime.datetime.now().year}/Outgoing-Doc/{record.get('id_expo', 0)}.pdf",
        'currentVersion': 1,
        'versions': [],
        'reference': None,
        'folder': None,
        'createdBy': created_by_user_id,
        'isDeleted': False,
        'deletedAt': None,
        'deletedBy': None,
        'isIndexed': False,
        'indexError': None,
        'lastIndexAttempt': None,
        'indexAttempts': 0,
        'createdAt': datetime.datetime.now()
    }

# Initialize data caches when app starts
initialize_data_caches()

if __name__ == '__main__':
    if not os.path.exists(app.config['UPLOAD_FOLDER']):
        os.makedirs(app.config['UPLOAD_FOLDER'])
    app.run(debug=True)