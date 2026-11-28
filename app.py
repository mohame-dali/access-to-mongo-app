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

try:
    import pyodbc
except ImportError:
    pyodbc = None

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(name)s: %(message)s'
)
logger = logging.getLogger(__name__)

app = Flask(__name__)
app.config['UPLOAD_FOLDER'] = 'uploads'
app.config['SECRET_KEY'] = 'dgdgdgkdgkdgkgd'

# MongoDB connection
client = MongoClient('mongodb://localhost:27017/')
db = client['document_management']

# Department name mapping for special cases
DEPARTMENT_MAPPING = {
    'الأفراد': 'RH',
    'الافراد': 'RH',  # Alternative spelling
    'USCQ': 'QT',
    'التخبير': 'OSM'  # Special case that will map to multiple departments
}

# Department IDs from your MongoDB collection
DEPARTMENT_IDS = {
    'LABO': '6864f2eb81b2c3f0ede811c2',
    'PKI': '6864f30581b2c3f0ede811d8',
    'QT': '6864f33281b2c3f0ede811f8',
    'RH': '6864f35981b2c3f0ede81214',
    'OSM': '6864f3d581b2c3f0ede81258'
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
            return render_template('tables.html', tables=tables, filename=file.filename)
        except Exception as e:
            flash(f'Error reading database: {str(e)}')
            return redirect(url_for('index'))
    
    return render_template('index.html')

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

@app.route('/convert/<filename>/<table_name>')
def convert_table(filename, table_name):
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
    try:
        df = export_access_table(filepath, table_name)
        
        if 'inpo' in table_name.lower():
            collection_name = 'incomingdocuments'
            transformed = [transform_incoming_record(row) for _, row in df.iterrows()]
        elif 'expo' in table_name.lower():
            collection_name = 'outgoingdocuments'
            transformed = [transform_outgoing_record(row) for _, row in df.iterrows()]
        else:
            flash(f"Table '{table_name}' doesn't match expected patterns (inpo/expo)")
            return redirect(url_for('index'))
        
        if transformed:
            db[collection_name].insert_many(transformed)
            flash(f"Successfully converted {len(transformed)} records from '{table_name}' to '{collection_name}'")
        else:
            flash(f"No valid records found in '{table_name}'")
        
        return redirect(url_for('index'))
    except Exception as e:
        flash(f"Error converting table: {str(e)}")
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
    """Convert department name to the proper MongoDB object format"""
    if pd.isna(dept_name) or dept_name in [None, '']:
        return None
    
    # Normalize the department name
    dept_name = str(dept_name).strip()
    
    # Check if this is a special case that needs mapping
    mapped_name = DEPARTMENT_MAPPING.get(dept_name, dept_name)
    
    # Check if the mapped name exists in our known departments
    if mapped_name in DEPARTMENT_IDS:
        return {
            'id': ObjectId(DEPARTMENT_IDS[mapped_name]),
            'name': mapped_name,
            '_id': ObjectId()
        }
    
    print(f"Warning: Department '{dept_name}' (mapped to '{mapped_name}') not found in known departments")
    return None

def transform_incoming_record(record):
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
        
        # Special handling for التخبير (OSM)
        if 'التخبير' in dept_names:
            # Add all special departments for التخبير case
            special_depts = ['LABO', 'PKI', 'RH', 'OSM', 'QT']
            for dept_name in special_depts:
                dept_obj = get_department_object(dept_name)
                if dept_obj:
                    assigned_to.append(dept_obj)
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
        'ocrText': None,
        'assignedTo': assigned_to,
        'answer': None,
        'responsibleUser': ObjectId("68650c4108ecfe7574b25cac"),
        'folder': None,
        'createdBy': ObjectId("6864f55781b2c3f0ede81385"),
        'createdAt': datetime.datetime.now(),
        '__v': 0
    }

def transform_outgoing_record(record):
    """Transform outgoing document with proper department mapping from dir_ext"""
    # Handle dates with exact preservation
    issue_date = parse_date_exact(record.get('date_trans_ex'))
    
    # Handle source department (must be from departments collection)
    source_dept_name = str(record.get('dir_int', '')).strip()
    source_dept = db.departments.find_one({'name': source_dept_name})
    
    # Handle assigned recipients from dir_ext
    assigned_to = []
    if 'dir_ext' in record and pd.notna(record['dir_ext']):
        ext_depts = [d.strip() for d in str(record['dir_ext']).split('#') if d.strip()]
        for ext_dept in ext_depts:
            dept = db.departments.find_one({'name': ext_dept})
            if dept:
                assigned_to.append({
                    'id': dept['_id'],
                    'name': dept['name'],
                    '_id': ObjectId()
                })

    return {
        '_id': ObjectId(),
        'serialNumber': int(record.get('id_expo', 0)),
        'year': issue_date.year if issue_date else datetime.datetime.now().year,
        'issueDate': issue_date if issue_date else datetime.datetime.now(),
        'typeDocument': str(record.get('type_ex', '')),
        'source': {
            'id': source_dept['_id'] if source_dept else ObjectId("6864f30581b2c3f0ede811d8"),
            'name': source_dept['name'] if source_dept else "PKI"
        },
        'assignedTo': assigned_to,
        'subject': str(record.get('sujet_ex', '')),
        'scannedDocument': f"courrier/{issue_date.year if issue_date else datetime.datetime.now().year}/Outgoing-Doc/{record.get('id_expo', 0)}.pdf",
        'createdBy': ObjectId("6864f55781b2c3f0ede81385"),
        'createdAt': datetime.datetime.now(),
        '__v': 0
    }

if __name__ == '__main__':
    if not os.path.exists(app.config['UPLOAD_FOLDER']):
        os.makedirs(app.config['UPLOAD_FOLDER'])
    app.run(debug=True)