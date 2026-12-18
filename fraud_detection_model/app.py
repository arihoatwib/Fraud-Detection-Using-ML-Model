# Import necessary modules
from flask import Flask, render_template, redirect, url_for, session, request, flash, jsonify,send_file, abort
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from wtforms import StringField, PasswordField, SubmitField, SelectField
from wtforms.validators import DataRequired, Length, Email, EqualTo
from apscheduler.schedulers.background import BackgroundScheduler
from logging.handlers import RotatingFileHandler
from fraud_detection_model.auth import auth_bp, mail, init_mail
from werkzeug.utils import secure_filename
from flask_socketio import SocketIO, emit
from flask_mail import Mail, Message
from flask_wtf import FlaskForm
from dotenv import load_dotenv
from bs4 import BeautifulSoup
from functools import wraps
import xgboost as xgb
import pandas as pd
import numpy as np
import requests
import datetime
import logging
import sqlite3
import pdfkit
import joblib
from xgboost import XGBClassifier
import json
import time
import os
import io
from playwright.sync_api import sync_playwright

load_dotenv()

# Load the pre-trained model
# Load the Python 3.14-compatible XGBoost model
MODEL_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    'model_compatible.json')

model = XGBClassifier()
model.load_model(MODEL_PATH)

print("XGBoost model loaded successfully from:", MODEL_PATH)

# Initialize the Flask app
app = Flask(__name__)
app.secret_key = os.urandom(24)
# Google reCAPTCHA configuration
app.config['RECAPTCHA_SITE_KEY'] = os.getenv('RECAPTCHA_SITE_KEY')
app.config['RECAPTCHA_SECRET_KEY'] = os.getenv('RECAPTCHA_SECRET_KEY')
PAGE_SIZE = 20  # Number of transactions to fetch per page

# Configure Flask-Mail
app.config['MAIL_SERVER'] = 'smtp.gmail.com'
app.config['MAIL_PORT'] = 587
app.config['MAIL_USE_TLS'] = True
app.config['MAIL_USE_SSL'] = False
app.config['MAIL_USERNAME'] = os.getenv('MAIL_USERNAME')
app.config['MAIL_PASSWORD'] = os.getenv('MAIL_PASSWORD')
app.config['MAIL_DEFAULT_SENDER'] = (
    'System Administrator',
    os.getenv('MAIL_USERNAME')
)

# Initialize shared Flask-Mail instance
init_mail(app)

# Initialize Flask-SocketIO
socketio = SocketIO(app, async_mode='threading')

# Register the authentication blueprint
app.register_blueprint(auth_bp)

# Initialize Flask-Login
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'

# Define the database path
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "users.db")

# Define the upload folder for profile pictures
UPLOAD_FOLDER = 'fraud_detection_model/static/profile_pics'
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif'}

# Configure the upload folder
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER

# Ensure the upload folder exists
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

# Define the upload folder for CSV files
CSV_UPLOAD_FOLDER = 'fraud_detection_model/uploads/'
app.config['CSV_UPLOAD_FOLDER'] = CSV_UPLOAD_FOLDER

# Ensure the upload folder for CSV files exists
os.makedirs(app.config['CSV_UPLOAD_FOLDER'], exist_ok=True)

# Define function to check if the file is a valid SQLite database
def is_valid_db(file_path):
    try:
        conn = sqlite3.connect(file_path)
        c = conn.cursor()
        c.execute("SELECT name FROM sqlite_master WHERE type='table';")
        conn.close()
        return True
    except sqlite3.DatabaseError:
        return False

# Delete the file if it's not a valid database
if os.path.exists(DB_PATH) and not is_valid_db(DB_PATH):
    try:
        os.remove(DB_PATH)
    except PermissionError:
        print(f"Failed to delete {DB_PATH}. File is in use by another process.")
        time.sleep(5)
        try:
            os.remove(DB_PATH)
        except PermissionError:
            print(f"Retry failed: Could not delete {DB_PATH}. Please close any other applications using this file.")

# Create the users table if it doesn't exist
def create_table():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS users
                 (id INTEGER PRIMARY KEY AUTOINCREMENT, 
                 username TEXT NOT NULL UNIQUE, 
                 email TEXT UNIQUE, 
                 password TEXT NOT NULL, 
                 profile_pic TEXT,
                 reset_token TEXT, 
                 reset_token_expiry DATETIME,
                 role TEXT NOT NULL DEFAULT 'user')''')
    conn.commit()
    conn.close()

create_table()

# Vaccum the database to optimize unused space
def get_db_file_size():
    return os.path.getsize(DB_PATH)

def vacuum_database():
    before_size = get_db_file_size()
    print(f"Database size before vacuum: {before_size} bytes")

    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('VACUUM')
    conn.commit()
    conn.close()

    after_size = get_db_file_size()
    print(f"Database size after vacuum: {after_size} bytes")

# Define a User class for Flask-Login
class User(UserMixin):
    def __init__(self, id, username, profile_pic, role):
        self.id = id
        self.username = username
        self.profile_pic = profile_pic
        self.role = role

# Define the user loader function
@login_manager.user_loader
def load_user(user_id):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT id, username, password, COALESCE(profile_pic, ''), role FROM users WHERE id = ?", (user_id,))
    user_data = c.fetchone()
    conn.close()
    if user_data:
        return User(user_data[0], user_data[1], user_data[3], user_data[4])  # Pass the role parameter
    return None

# Logging configuration
handler = RotatingFileHandler('app.log', maxBytes=10000, backupCount=1)
handler.setLevel(logging.INFO)
app.logger.addHandler(handler)

# Define the registration form
class RegistrationForm(FlaskForm):
    username = StringField('Username', validators=[DataRequired(), Length(min=4, max=20)])
    email = StringField('Email', validators=[DataRequired(), Email()])
    password = PasswordField('Password', validators=[DataRequired(), Length(min=8)])
    confirm_password = PasswordField('Confirm Password', validators=[DataRequired(), EqualTo('password')])
    role = SelectField('Role', choices=[('user', 'User')], validators=[DataRequired()])
    submit = SubmitField('Sign Up')

# Define the login form
class LoginForm(FlaskForm):
    username = StringField('Username', validators=[DataRequired(), Length(min=4, max=20)])
    password = PasswordField('Password', validators=[DataRequired()])
    submit = SubmitField('Log In')

# Define a function to check if a file has an allowed extension
def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

# Define the main route, point it to home_page.html
@app.route('/')
def home_page():
    return render_template('home_page.html')

# Define the login route
@app.route('/login', methods=['GET', 'POST'])
def login():
    form = LoginForm()
    if form.validate_on_submit():
        # Verify Google reCAPTCHA v2 response
        captcha_response = request.form.get('g-recaptcha-response')
        captcha_secret = app.config.get('RECAPTCHA_SECRET_KEY')

        if not captcha_response:
            flash('Please complete the reCAPTCHA verification.', 'danger')
            return render_template('login.html', form=form)

        if not captcha_secret:
            app.logger.error('RECAPTCHA_SECRET_KEY is not configured.')
            flash('CAPTCHA verification is temporarily unavailable.', 'danger')
            return render_template('login.html', form=form)

        try:
            captcha_verification = requests.post(
                'https://www.google.com/recaptcha/api/siteverify',
                data={
                    'secret': captcha_secret,
                    'response': captcha_response,
                    'remoteip': request.remote_addr
                },
                timeout=10
            )

            captcha_result = captcha_verification.json()

            if not captcha_result.get('success'):
                app.logger.warning(
                    'reCAPTCHA verification failed: %s',
                    captcha_result.get('error-codes', [])
                )
                flash('reCAPTCHA verification failed. Please try again.', 'danger')
                return render_template('login.html', form=form)

        except requests.RequestException:
            app.logger.exception('Could not communicate with Google reCAPTCHA.')
            flash('Unable to verify CAPTCHA. Please try again.', 'danger')
            return render_template('login.html', form=form)
        username = form.username.data
        password = form.password.data
        
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("SELECT id, username, password, COALESCE(profile_pic, ''), role FROM users WHERE username = ?", (username,))
        user_data = c.fetchone()
        conn.close()

        if user_data:
            stored_password_hash = user_data[2]
            user_role = user_data[4]  # Get the user's role

            print(f"Stored password hash: {stored_password_hash}")  # Debug statement
            print(f"Entered password: {password}")  # Debug statement

            if check_password_hash(stored_password_hash, password):
                # Create a user object and login the user
                user = User(id=user_data[0], username=user_data[1], profile_pic=user_data[3], role=user_role)
                login_user(user)
                flash('Login successful!')

                # Add session handling here
                session['user_id'] = user.id
                session['username'] = user.username
                session['role'] = user.role

                # Redirect based on the user's role
                if user_role == 'admin':
                    return redirect(url_for('admin_dashboard'))
                elif user_role == 'user':
                    return redirect(url_for('payment'))
            else:
                flash('Invalid password.')
        else:
            flash('Invalid username.')

    return render_template('login.html', form=form)

# Define the profile pic preprocessor function
@app.context_processor
def inject_profile_pic():
    profile_pic = current_user.profile_pic if current_user.is_authenticated else None
    return dict(profile_pic=profile_pic)

# Define the upload_profile_pic route
@app.route('/upload_profile_pic', methods=['POST'])
@login_required
def upload_profile_pic():
    next_url = request.args.get('next') or url_for('index')
    app.logger.debug(f'Next URL: {next_url}')
    
    if 'profile_pic' not in request.files:
        flash('No file part')
        return redirect(next_url)
    
    file = request.files['profile_pic']
    if file.filename == '':
        flash('No selected file')
        return redirect(next_url)
    
    if file and allowed_file(file.filename):
        filename = secure_filename(file.filename)
        file_path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        file.save(file_path)
        
        # Update user profile picture in the database
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("UPDATE users SET profile_pic = ? WHERE id = ?", (filename, current_user.id))
        conn.commit()
        conn.close()
        
        flash('Profile picture updated successfully')
        return redirect(next_url)
    
    flash('Invalid file format')
    return redirect(next_url)

# Define the registration route
@app.route('/register', methods=['GET', 'POST'])
def register():
    form = RegistrationForm()
    if form.validate_on_submit():
        username = form.username.data
        email = form.email.data
        password = form.password.data
        role = form.role.data
        hashed_password = generate_password_hash(password, method='pbkdf2:sha256')
        
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        try:
            c.execute("INSERT INTO users (username, email, password, role) VALUES (?, ?, ?, ?)", (username, email, hashed_password, role))
            conn.commit()
            
            # Set the first registered user as admin
            user_id = c.lastrowid
            if user_id == 1:
                c.execute("UPDATE users SET role = 'admin' WHERE id = ?", (user_id,))
                conn.commit()
                
            flash('Registration successful! Please log in.', 'success')
            return redirect(url_for('login'))
        except sqlite3.IntegrityError:
            flash('Username or email already exists.', 'danger')
        finally:
            conn.close()
    return render_template('register.html', form=form)

# Define the prediction route
@app.route('/prediction', methods=['POST'])
@login_required
def prediction():
    try:
        # Validate and convert inputs
        Trans_type = int(request.form['type'])
        Amount = float(request.form['amount'])
        OldbalanceOrg = float(request.form['oldbalanceOrg'])
        NewbalanceOrig = float(request.form['newbalanceOrig'])
        
        # Ensure the array is of the correct type
        arr = np.array([[Trans_type, Amount, OldbalanceOrg, NewbalanceOrig]], dtype=np.float32)

        # Predict
        pred = model.predict(arr)
        prediction_text = 'Fraud' if pred[0] == 1 else 'Not Fraud'

        return render_template('index.html', prediction_text=prediction_text)

    except ValueError as e:
        # Handle conversion errors
        return render_template('index.html', error=f"Input conversion error: {e}")

    except xgb.core.XGBoostError as e:
        # Specific handling for XGBoost errors
        return render_template('index.html', error=f"Model prediction error: {e}")

    except Exception as e:
        # General error handling
        return render_template('index.html', error=f"An unexpected error occurred: {e}")

# Define the Upload CSV route
@app.route('/upload', methods=['POST'])
def upload():
    if 'file' not in request.files:
        return "No file part", 400

    file = request.files['file']

    if file.filename == '':
        return "No selected file", 400

    if file and file.filename.endswith('.csv'):
        file_path = os.path.join(app.config['CSV_UPLOAD_FOLDER'], file.filename)
        file.save(file_path)
        
        df = pd.read_csv(file_path)
        conn = sqlite3.connect(DB_PATH)
        df.to_sql('Transactions', conn, if_exists='append', index=False)
        conn.close()
        return "File uploaded and data saved to database", 200
    return "Invalid file format", 400

# Predict route to predict transactions for fraud or not-fraud
@app.route('/predict', methods=['GET'])
def predict():
    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        
        # Fetch all transactions
        cursor.execute("SELECT * FROM Transactions")
        transactions = cursor.fetchall()
        
        # Define the columns for the DataFrame
        columns = ['step', 'type', 'amount', 'nameOrig', 'oldbalanceOrg', 'newbalanceOrig', 'nameDest', 'oldbalanceDest', 'newbalanceDest', 'isFraud', 'isFlaggedFraud']
        df = pd.DataFrame(transactions, columns=columns)

        # Map the 'type' column to numerical values for the model
        type_mapping = {"CASH_OUT": 1, "PAYMENT": 2, "CASH_IN": 3, "TRANSFER": 4, "DEBIT": 5}
        reverse_type_mapping = {v: k for k, v in type_mapping.items()}
        df["type"] = df["type"].map(type_mapping)

        # Ensure no NaN values are present after mapping
        if df["type"].isnull().any():
            return "Error: Invalid transaction types found in data.", 500

        # Prepare the feature matrix
        X = np.array(df[['type', 'amount', 'oldbalanceOrg', 'newbalanceOrig']], dtype=np.float32)

        # Predict using the pre-trained model
        predictions = model.predict(X)
        df['Prediction'] = predictions

        # Map the 'type' column back to categorical values for display
        df["type"] = df["type"].map(reverse_type_mapping)

        # Save predictions to dashboard table
        cursor.executemany("""
            INSERT INTO dashboard (type, amount, oldbalanceorg, newbalanceorg, prediction)
            VALUES (?, ?, ?, ?, ?)
        """, df[['type', 'amount', 'oldbalanceOrg', 'newbalanceOrig', 'Prediction']].values.tolist())
        
        conn.commit()
        
        # Fetch first 20 fraudulent transactions for immediate display to user
        cursor.execute("SELECT * FROM dashboard WHERE prediction = 1 LIMIT 20")
        fraud_transactions = cursor.fetchall()

        conn.close()

        # Convert fetched data to JSON serializable format
        fraud_transactions_list = []
        for transaction in fraud_transactions:
            transaction_dict = {
                'type': transaction[1],
                'amount': transaction[2],
                'oldbalanceorg': transaction[3],
                'newbalanceorg': transaction[4],
                'prediction': transaction[5]
            }
            fraud_transactions_list.append(transaction_dict)

        return jsonify(fraud_transactions_list), 200

    except Exception as e:
        print(f"Error during prediction process: {e}")
        return "An error occurred during prediction.", 500

# Define the get_fraudulent_transactions route
@app.route('/get_fraudulent_transactions', methods=['GET'])
def get_fraudulent_transactions():
    try:
        page = request.args.get('page', 1, type=int)
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()

        offset = (page - 1) * PAGE_SIZE
        cursor.execute("SELECT * FROM dashboard WHERE prediction = 1 LIMIT ? OFFSET ?", (PAGE_SIZE, offset))
        fraudulent_transactions = cursor.fetchall()

        transactions = []
        for trans in fraudulent_transactions:
            transaction = {
                'type': trans[1],
                'amount': trans[2],
                'oldbalanceorg': trans[3],
                'newbalanceorg': trans[4],
                'prediction': trans[5]
            }
            transactions.append(transaction)

        conn.close()

        return jsonify({'transactions': transactions}), 200

    except Exception as e:
        print(f"Error fetching fraudulent transactions: {e}")
        return "An error occurred while fetching fraudulent transactions.", 500

# Define the dashboard_data fetch route
@app.route('/get_dashboard_data', methods=['GET', 'POST'])
def get_dashboard_data():
    try:
        if request.method == 'POST':
            data = request.get_json()
            if not data:
                raise ValueError("No data received or data format is incorrect.")

            print("Received table data:", data)  # Debugging line

            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            conn.close()

        # GET method: Fetch data for dashboard charts
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()

        cursor.execute("SELECT COUNT(*) FROM dashboard WHERE prediction = 1")
        fraudulent_count = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM dashboard WHERE prediction = 0")
        non_fraudulent_count = cursor.fetchone()[0]

        cursor.execute("SELECT type, COUNT(*) FROM dashboard GROUP BY type")
        type_analysis = cursor.fetchall()
        type_analysis_dict = {type: count for type, count in type_analysis}

        cursor.execute("""
            SELECT type, prediction, COUNT(*)
            FROM dashboard
            GROUP BY type, prediction
        """)
        type_fraud_analysis = cursor.fetchall()
        type_fraud_analysis_dict = {}
        for type, prediction, count in type_fraud_analysis:
            if type not in type_fraud_analysis_dict:
                type_fraud_analysis_dict[type] = [0, 0]
            type_fraud_analysis_dict[type][prediction] = count

        conn.close()

        return jsonify({
            'fraudulent_count': fraudulent_count,
            'non_fraudulent_count': non_fraudulent_count,
            'type_analysis': type_analysis_dict,
            'type_fraud_analysis': type_fraud_analysis_dict
        }), 200

    except ValueError as ve:
        print(f"ValueError: {ve}")
        return jsonify({"error": str(ve)}), 400
    except sqlite3.DatabaseError as db_err:
        print(f"DatabaseError: {db_err}")
        return jsonify({"error": "Database error occurred."}), 500
    except Exception as e:
        print(f"Error fetching dashboard data: {e}")
        return jsonify({"error": "An unexpected error occurred."}), 500

# Define the download report route. Generate a complete dashboard PDF using Playwright

def generate_dashboard_pdf(dashboard_url, filename, chart_ids):
    browser = None
    context = None

    try:
        session_cookie_name = app.config.get(
            'SESSION_COOKIE_NAME', 'session'
        )
        session_cookie_value = request.cookies.get(session_cookie_name)

        if not session_cookie_value:
            return jsonify({
                'error': 'Your login session has expired. Please log in again.'
            }), 401

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True,
                args=[
                    '--no-sandbox',
                    '--disable-dev-shm-usage',
                    '--disable-gpu'
                ]
            )

            context = browser.new_context()

            # Transfer the logged-in user's Flask session to Chromium.
            context.add_cookies([{
                'name': session_cookie_name,
                'value': session_cookie_value,
                'url': request.host_url.rstrip('/') + '/',
                'httpOnly': True,
                'secure': request.is_secure,
                'sameSite': 'Lax'
            }])

            page = context.new_page()

            # Capture JavaScript errors without preventing PDF generation.
            page.on(
                "pageerror",
                lambda error: app.logger.error(
                    "PDF browser JavaScript error: %s", error
                )
            )

            page.on(
                "console",
                lambda message: app.logger.error(
                    "PDF browser console error: %s", message.text
                ) if message.type == "error" else None
            )

            # Open the actual dashboard.
            page.goto(
                dashboard_url,
                wait_until='domcontentloaded',
                timeout=60000
            )

            # Allow dashboard content, tables and charts to load.
            # Preserve the dashboard's normal screen appearance.
            page.emulate_media(media='screen')

            # Allow dashboard content to finish rendering.
            page.wait_for_timeout(8000)

            # Expand the page to accommodate the full dashboard.
            page.evaluate("""
                () => {
                    document.body.style.height = 'auto';
                    document.body.style.minHeight = '0';
                    document.body.style.overflow = 'visible';

                    document.documentElement.style.height = 'auto';
                    document.documentElement.style.overflow = 'visible';

                    document.querySelectorAll('*').forEach(element => {
                        const style = window.getComputedStyle(element);

                        if (
                            style.overflow === 'hidden' ||
                            style.overflowY === 'auto' ||
                            style.overflowY === 'scroll'
                        ) {
                            element.style.overflow = 'visible';
                            element.style.maxHeight = 'none';
                            element.style.height = 'auto';
                        }
                    });
                }
            """)

            # Allow the expanded dashboard to settle.
            page.wait_for_timeout(2000)

            # Generate a multi-page PDF containing the full dashboard.
            pdf_bytes = page.pdf(
                format='A4',
                landscape=True,
                print_background=True,
                prefer_css_page_size=False,
                display_header_footer=False,
                scale=0.85,
                margin={
                    'top': '10mm',
                    'bottom': '10mm',
                    'left': '10mm',
                    'right': '10mm'
                }
            )

            return send_file(
                io.BytesIO(pdf_bytes),
                mimetype='application/pdf',
                download_name=filename,
                as_attachment=True
            )

    except Exception as e:
        app.logger.exception(
            'Dashboard PDF generation failed: %s', e
        )

        return jsonify({
            'error': 'Unable to generate the dashboard PDF.',
            'details': str(e)
        }), 500

    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass

        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass

# Define the admin_required decorator
def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session or session.get('role') != 'admin':
            flash('You are not authorized to access this page.', 'danger')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function

# Define the user_required decorator
def user_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session or session.get('role') != 'user':
            flash('You are not authorized to access this page.', 'danger')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function

# Define the dashboard route
@app.route('/dashboard')
@login_required
@admin_required
def dashboard():
    return render_template('dashboard.html')

# Define the index route
@app.route('/index')
@login_required
@admin_required
def index():
    return render_template('index.html')

# Define the dash_board route
@app.route('/dash_board')
@login_required
@admin_required
def dash_board():
    if current_user.role == 'admin':
        return render_template('dash_board.html')
    return 'Access denied', 403

# Download the Dashboard report (dashboard.html)
@app.route('/download_report', methods=['GET'])
@login_required
@admin_required
def download_report():
    return generate_dashboard_pdf(
        dashboard_url=url_for('dashboard', _external=True),
        filename='dashboard_report.pdf',
        chart_ids=[
            'fraudChart',
            'typeChart',
            'typeFraudChart'
        ]
    )


# Download the Fraud Analysis Dashboard report (dash_board.html)
@app.route('/download_fraud_analysis_report', methods=['GET'])
@login_required
@admin_required
def download_fraud_analysis_report():
    return generate_dashboard_pdf(
        dashboard_url=url_for('dash_board', _external=True),
        filename='fraud_analysis_report.pdf',
        chart_ids=[
            'dailyChart',
            'weeklyChart',
            'monthlyChart',
            'statusChart'
        ]
    )

# Define the error handler
@app.errorhandler(401)
def unauthorized(error):
    flash('Unauthorized access. Please log in with appropriate credentials.', 'danger')
    return redirect(url_for('login'))

# Define the admin_dashboard route
@app.route('/admin_dashboard')
@login_required
@admin_required
def admin_dashboard():
    return render_template('admin_dashboard.html')

# Define the payment route
@app.route('/payment', methods=['GET', 'POST'])
@login_required
def payment():
    if request.method == 'POST':
        form_data = request.form.to_dict()
        form_data['cartData'] = json.loads(form_data.get('cartData'))
        # Queue the background job
        process_payment.delay(form_data, current_user.id)

        flash('Payment submitted. You will receive an email with the status shortly.', 'success')
        return redirect(url_for('main'))
    return render_template('payment.html')

# Define the predict_payment route
@app.route('/predict_payment', methods=['POST'])
def predict_payment():
    data = request.get_json()
    type_mapping = {
        "CASH_OUT": 1,
        "PAYMENT": 2,
        "CASH_IN": 3,
        "TRANSFER": 4,
        "DEBIT": 5
    }
    
    try:
        # Convert the transaction type to its corresponding integer value
        transaction_type = data['transactionType']
        Trans_type = type_mapping.get(transaction_type)
        
        if Trans_type is None:
            raise ValueError(f"Invalid transaction type: {transaction_type}")

        Amount = float(data['amount'])
        OldbalanceOrg = float(data['oldBalance'])
        NewbalanceOrig = float(data['newBalance'])

        # Prepare the feature matrix
        arr = np.array([[Trans_type, Amount, OldbalanceOrg, NewbalanceOrig]], dtype=np.float32)
        pred = model.predict(arr)
        prediction = 'Fraud' if pred[0] == 1 else 'Not Fraud'

        # Log transaction
        app.logger.info(f"Transaction prediction: {prediction}")

        # Save transaction to database
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute('''
            INSERT INTO payments (
                user_id, transaction_type, amount, old_balance, new_balance, 
                card_number, expiry_date, cvv, email, status, timestamp
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ''', (
            current_user.id, transaction_type, Amount, OldbalanceOrg, NewbalanceOrig, 
            data['cardNumber'], data['expiryDate'], data['cvv'], data['email'], prediction
        ))
        payment_id = c.lastrowid
        conn.commit()
        conn.close()

        # Send payment for processing
        response = requests.post(
            url_for('process_payment', _external=True),
            json={'id': payment_id, 'email': data['email']}
        )

        return jsonify(prediction=prediction, processing_status=response.json())
    except ValueError as e:
        return jsonify(error=f"Input conversion error: {e}")
    except xgb.core.XGBoostError as e:
        return jsonify(error=f"Model prediction error: {e}")
    except Exception as e:
        return jsonify(error=f"An unexpected error occurred: {e}")

# Define the process_payment route
@app.route('/process_payment', methods=['POST'])
def process_payment():
    data = request.get_json()
    try:
        app.logger.info("Processing payment for ID: %s", data['id'])

        # Retrieve the payment status from the payments table
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute('SELECT status, email FROM payments WHERE id = ?', (data['id'],))
        result = c.fetchone()
        conn.close()

        if result is None:
            app.logger.error("Payment not found for ID: %s", data['id'])
            return jsonify(error='Payment not found'), 500

        payment_status = result[0]
        user_email = result[1]
        status = 'success'
        console_msg = ''

        app.logger.info("Payment status for ID %s: %s", data['id'], payment_status)

        # Send email to the user
        try:
            msg = Message('Transaction Status', sender=('System Administrator', os.getenv('MAIL_USERNAME')), recipients=[user_email])
            if payment_status == 'Fraud':
                msg.body = 'Your transaction has been flagged as fraudulent!!! Please contact us immediately.'
                status = 'Fraud'
                console_msg = 'Payment flagged Fraud. Contact HelpDesk Immediately.'
            else:
                msg.body = 'Your transaction has been processed successfully.'
            mail.send(msg)
            app.logger.info("Email sent to %s", user_email)
        except Exception as e:
            app.logger.error("Error sending email: %s", e)
            return jsonify(error=f"Error sending email: {e}")

        # Notify fraud analysts via WebSocket
        try:
            socketio.emit('transaction_update', {'status': status, 'details': {'payment_id': data['id']}}, broadcast=True)
            app.logger.info("WebSocket notification sent for payment ID %s", data['id'])
        except Exception as e:
            app.logger.error("Error emitting WebSocket notification: %s", e)
            return jsonify(error=f"Error emitting WebSocket notification: {e}")

        return jsonify(status=status, console_msg=console_msg)
    except Exception as e:
        app.logger.error("Unexpected error: %s", e)
        return jsonify(error=f"An unexpected error occurred: {e}")

# Define the analytics route
@app.route('/analytics')
@login_required
@admin_required
def analytics():
    if current_user.role != 'admin':
        return jsonify({'error': 'Access denied'}), 403

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    try:
        # Daily totals
        c.execute('''SELECT COUNT(*), COALESCE(SUM(amount), 0), 
                     SUM(CASE WHEN status = 'Fraud' THEN 1 ELSE 0 END), 
                     COALESCE(SUM(CASE WHEN status = 'Fraud' THEN amount ELSE 0 END), 0), 
                     SUM(CASE WHEN status = 'Not Fraud' THEN 1 ELSE 0 END),
                     COALESCE(SUM(CASE WHEN status = 'Not Fraud' THEN amount ELSE 0 END), 0)
                     FROM payments WHERE DATE(timestamp) = DATE('now')''')
        daily_count, daily_total, daily_fraud_count, daily_fraud_total, daily_not_fraud_count, daily_not_fraud_total = c.fetchone()

        # Weekly totals
        c.execute('''SELECT COUNT(*), COALESCE(SUM(amount), 0), 
                     SUM(CASE WHEN status = 'Fraud' THEN 1 ELSE 0 END), 
                     COALESCE(SUM(CASE WHEN status = 'Fraud' THEN amount ELSE 0 END), 0), 
                     SUM(CASE WHEN status = 'Not Fraud' THEN 1 ELSE 0 END),
                     COALESCE(SUM(CASE WHEN status = 'Not Fraud' THEN amount ELSE 0 END), 0)
                     FROM payments WHERE DATE(timestamp) >= DATE('now', '-7 days')''')
        weekly_count, weekly_total, weekly_fraud_count, weekly_fraud_total, weekly_not_fraud_count, weekly_not_fraud_total = c.fetchone()

        # Monthly totals
        c.execute('''SELECT COUNT(*), COALESCE(SUM(amount), 0), 
                     SUM(CASE WHEN status = 'Fraud' THEN 1 ELSE 0 END), 
                     COALESCE(SUM(CASE WHEN status = 'Fraud' THEN amount ELSE 0 END), 0), 
                     SUM(CASE WHEN status = 'Not Fraud' THEN 1 ELSE 0 END),
                     COALESCE(SUM(CASE WHEN status = 'Not Fraud' THEN amount ELSE 0 END), 0)
                     FROM payments WHERE DATE(timestamp) >= DATE('now', 'start of month')''')
        monthly_count, monthly_total, monthly_fraud_count, monthly_fraud_total, monthly_not_fraud_count, monthly_not_fraud_total = c.fetchone()

        # Success and fraudulent payments
        c.execute('''SELECT status, COUNT(*), COALESCE(SUM(amount), 0) 
                     FROM payments GROUP BY status''')
        status_counts = c.fetchall()

        # Prepare data for JSON response
        analytics_data = {
            'daily_count': daily_count,
            'daily_total': daily_total,
            'daily_fraud_count': daily_fraud_count,
            'daily_fraud_total': daily_fraud_total,
            'daily_not_fraud_count': daily_not_fraud_count,
            'daily_not_fraud_total': daily_not_fraud_total,
            'weekly_count': weekly_count,
            'weekly_total': weekly_total,
            'weekly_fraud_count': weekly_fraud_count,
            'weekly_fraud_total': weekly_fraud_total,
            'weekly_not_fraud_count': weekly_not_fraud_count,
            'weekly_not_fraud_total': weekly_not_fraud_total,
            'monthly_count': monthly_count,
            'monthly_total': monthly_total,
            'monthly_fraud_count': monthly_fraud_count,
            'monthly_fraud_total': monthly_fraud_total,
            'monthly_not_fraud_count': monthly_not_fraud_count,
            'monthly_not_fraud_total': monthly_not_fraud_total,
            'status_counts': [{'status': row[0], 'count': row[1], 'amount': row[2]} for row in status_counts]
        }

        # If the request is via AJAX, return JSON
        if request.headers.get('Accept') == 'application/json':
            return jsonify(analytics_data)

        # Otherwise, render the HTML template
        return render_template('analytics.html', analytics_data=analytics_data)

    except Exception as e:
        return jsonify({'error': str(e)}), 500

    finally:
        conn.close()

# Define the get_flagged_payments route
@app.route('/get_flagged_payments', methods=['GET'])
def get_flagged_payments():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    
    # Join the payments and users tables to get the username
    c.execute("""
        SELECT p.id, u.username, p.amount, p.card_number, p.status 
        FROM payments p
        JOIN users u ON p.user_id = u.id
        WHERE p.status = 'Fraud'
    """)
    flagged_payments = c.fetchall()
    conn.close()

    # Transform the data into a list of dictionaries
    payments_list = [{
        'id': payment[0],
        'user': payment[1],
        'amount': payment[2],
        'cardNumber': payment[3],
        'status': payment[4]
    } for payment in flagged_payments]

    return jsonify({'flaggedPayments': payments_list})

# Function to send email notifications
def send_email(recipient, subject, body):
    msg = Message(subject, sender=('System Administrator', os.getenv('MAIL_USERNAME')), recipients=[recipient])
    msg.body = body
    mail.send(msg)

# Define the update_payment_status route
@app.route('/update_payment_status', methods=['POST'])
def update_payment_status():
    data = request.json
    payment_id = data.get('id')
    action = data.get('status')  # This indicates the action taken by the admin (approve or reject)

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT user_id, email, status FROM payments WHERE id = ?", (payment_id,))
    user_data = c.fetchone()

    if user_data:
        user_email = user_data[1]
        current_status = user_data[2]
        new_status = 'Not Fraud' if action == 'approved' else 'Fraud'

        if current_status == 'Fraud':
            c.execute("UPDATE payments SET status = ? WHERE id = ?", (new_status, payment_id))
            conn.commit()
            conn.close()

            # Send email notification to the user
            subject = f"Payment Status Update: {new_status.capitalize()}"
            body = f"Dear {user_data[0]},\n\nYour payment with ID {payment_id} has been {new_status}.\n\nRegards,\nRoyalTech Company (U) LTD"
            send_email(user_email, subject, body)

            return jsonify({'message': f'Payment status updated to {new_status} and user notified via email.'}), 200
        else:
            conn.close()
            return jsonify({'error': 'Payment status is not Fraud. Only Fraud payments can be approved or rejected.'}), 400
    else:
        conn.close()
        return jsonify({'error': 'Payment not found.'}), 404

# Define the save cart route
@app.route('/save_cart', methods=['POST'])
def save_cart():
    session['cart'] = request.json
    return jsonify({'status': 'success'})
   
# Define the get cart route
@app.route('/get_cart', methods=['GET'])
def get_cart():
    cart_data = session.get('cart', [])
    return jsonify({'cart': cart_data}) 

# Define the store_order_data route
@app.route('/store_order_data', methods=['POST'])
def store_order_data():
    if 'user_id' not in session:
        return redirect(url_for('login'))

    user_id = session['user_id']
    orders = request.json

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    for order in orders:
        order_id = order['orderId']
        service_name = order['service']
        quantity = order['quantity']
        amount = order['price'] * quantity

        c.execute('''
            INSERT INTO orders (order_id, service_name, quantity, amount, user_id)
            VALUES (?, ?, ?, ?, ?)
        ''', (order_id, service_name, quantity, amount, user_id))

    conn.commit()
    conn.close()
    session.pop('cart', None)
    return jsonify({'status': 'success'}), 200

# Define the get__order_details route
@app.route('/get_order_details', methods=['GET'])
def get_order_details():
    if 'user_id' not in session:
        return jsonify({"error": "Not logged in"}), 401

    user_id = session['user_id']

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        SELECT order_id, amount FROM orders WHERE user_id = ? ORDER BY order_date DESC LIMIT 1
    ''', (user_id,))
    order = c.fetchone()
    conn.close()

    if order:
        return jsonify({
            "orderId": order[0],
            "amount": order[1]
        })
    else:
        return jsonify({"error": "No orders found"}), 404

@socketio.on('connect')
def handle_connect():
    if current_user.is_authenticated and current_user.role == 'admin':
        emit('connected', {'data': 'Connected to real-time updates'})

# Define the logout route
@app.route('/logout')
@login_required
def logout():
    logout_user()
    session.pop('cart', None)  # Clear cart session on logout
    flash('You have been logged out.')
    return redirect(url_for('home_page'))

# Running the flask app
if __name__ == '__main__':
    # Set up the scheduler
    scheduler = BackgroundScheduler()
    # Schedule the vacuum_database function to run every day at midnight
    scheduler.add_job(vacuum_database, 'cron', hour=0)
    # Start the scheduler
    scheduler.start()
    
    try:
        socketio.run(app, debug=True)
    except (KeyboardInterrupt, SystemExit):
        scheduler.shutdown()
