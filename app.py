"""
Enhanced Educational Bot Application
Features:
- Faculty-Department-Grade-Semester organization
- Word/PDF document processing
- Enhanced conversation logging with sessions
- Developer section for book uploads
- User file/image uploads in chat
- Multi-department support
"""

from flask import Flask, render_template, request, jsonify, session, send_from_directory, redirect, url_for
from flask_cors import CORS
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
import os
import json
import sqlite3
import hashlib
import time
import uuid
import threading
from datetime import datetime, timedelta
import google.generativeai as genai
from dotenv import load_dotenv

# Import our custom utilities
from utils.database_init import init_enhanced_database, insert_initial_enhanced_data
from utils.file_processor import FileProcessor, allowed_file, get_file_info

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv('SECRET_KEY', 'your-secret-key-here')
CORS(app)

# Configuration
UPLOAD_FOLDER = 'uploads'
BOOKS_FOLDER = os.path.join(UPLOAD_FOLDER, 'books')
CHAT_FILES_FOLDER = os.path.join(UPLOAD_FOLDER, 'chat_files')
MAX_FILE_SIZE = 16 * 1024 * 1024  # 16MB
DATABASE_PATH = 'database/educational_bot.db'

# Ensure upload directories exist
for folder in [UPLOAD_FOLDER, BOOKS_FOLDER, CHAT_FILES_FOLDER]:
    os.makedirs(folder, exist_ok=True)

# Initialize Gemini AI
genai.configure(api_key=os.getenv('GEMINI_API_KEY'))
model = genai.GenerativeModel('gemini-1.5-flash')

# Initialize file processor
file_processor = FileProcessor()

def get_db_connection():
    """Get database connection with row factory"""
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def log_conversation(session_id, message_type, user_question=None, bot_response=None, 
                    file_info=None, response_time_ms=None, sources=None):
    """Log conversation message to database"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute("""
            INSERT INTO conversations (session_id, message_type, user_question, bot_response, 
                                    file_info, response_time_ms, sources)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (session_id, message_type, user_question, bot_response, 
              json.dumps(file_info) if file_info else None, 
              response_time_ms, json.dumps(sources) if sources else None))

        # Update session activity
        cursor.execute("""
            UPDATE conversation_sessions 
            SET last_activity = CURRENT_TIMESTAMP, message_count = message_count + 1
            WHERE session_id = ?
        """, (session_id,))

        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Error logging conversation: {e}")

def create_or_get_session(session_id=None, faculty_id=None, grade_id=None, 
                         semester_id=None, department_ids=None):
    """Create or get conversation session"""
    if not session_id:
        session_id = str(uuid.uuid4())

    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # Check if session exists
        cursor.execute("SELECT * FROM conversation_sessions WHERE session_id = ?", (session_id,))
        existing = cursor.fetchone()

        if not existing:
            # Create new session
            cursor.execute("""
                INSERT INTO conversation_sessions 
                (session_id, user_ip, user_agent, faculty_id, grade_id, semester_id, department_ids)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (session_id, request.remote_addr, request.headers.get('User-Agent'),
                  faculty_id, grade_id, semester_id, 
                  json.dumps(department_ids) if department_ids else None))
            conn.commit()

        conn.close()
        return session_id
    except Exception as e:
        print(f"Error creating session: {e}")
        return str(uuid.uuid4())

def search_in_books(query, faculty_id=None, grade_id=None, semester_id=None, department_ids=None):
    """Search for relevant content in uploaded books"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # Build query based on filters
        where_conditions = ["processing_status = 'completed'", "content_text IS NOT NULL"]
        params = []

        if faculty_id:
            where_conditions.append("faculty_id = ?")
            params.append(faculty_id)

        if grade_id:
            where_conditions.append("grade_id = ?")
            params.append(grade_id)

        if semester_id:
            where_conditions.append("semester_id = ?")
            params.append(semester_id)

        if department_ids:
            # Join with book_departments for department filtering
            dept_placeholders = ','.join(['?' for _ in department_ids])
            where_conditions.append(f"""
                id IN (SELECT book_id FROM book_departments WHERE department_id IN ({dept_placeholders}))
            """)
            params.extend(department_ids)

        where_clause = " AND ".join(where_conditions)

        cursor.execute(f"""
            SELECT id, title, content_text, filename
            FROM books 
            WHERE {where_clause}
            ORDER BY created_at DESC
        """, params)

        books = cursor.fetchall()
        relevant_content = []

        query_lower = query.lower()

        for book in books:
            content = book['content_text']
            if content and query_lower in content.lower():
                # Extract relevant snippets
                lines = content.split('\n')
                relevant_lines = [line for line in lines if query_lower in line.lower()]

                if relevant_lines:
                    relevant_content.append({
                        'book_id': book['id'],
                        'title': book['title'],
                        'filename': book['filename'],
                        'snippets': relevant_lines[:3]  # Top 3 relevant lines
                    })

        conn.close()
        return relevant_content

    except Exception as e:
        print(f"Error searching books: {e}")
        return []

def get_gemini_response(prompt, context=None, session_id=None):
    """Get response from Gemini AI with context from books"""
    start_time = time.time()

    try:
        # Search for relevant content in books
        book_context = []
        if session_id:
            # Get session info for context
            conn = get_db_connection()
            cursor = conn.cursor()
            cursor.execute("""
                SELECT faculty_id, grade_id, semester_id, department_ids 
                FROM conversation_sessions WHERE session_id = ?
            """, (session_id,))
            session_info = cursor.fetchone()
            conn.close()

            if session_info:
                dept_ids = json.loads(session_info['department_ids']) if session_info['department_ids'] else None
                book_context = search_in_books(
                    prompt, 
                    session_info['faculty_id'], 
                    session_info['grade_id'], 
                    session_info['semester_id'], 
                    dept_ids
                )

        # Build enhanced prompt with context
        enhanced_prompt = prompt
        sources_used = []

        if book_context:
            context_text = "\n\nContext from educational materials:\n"
            for item in book_context:
                context_text += f"\nFrom '{item['title']}' ({item['filename']}):\n"
                for snippet in item['snippets']:
                    context_text += f"- {snippet}\n"
                sources_used.append(item['book_id'])

            enhanced_prompt = f"{prompt}{context_text}\n\nPlease provide a comprehensive answer based on the above context and your knowledge."

        # Get AI response
        response = model.generate_content(enhanced_prompt)
        response_time = int((time.time() - start_time) * 1000)

        # Log the conversation
        if session_id:
            log_conversation(
                session_id, 'bot', user_question=prompt, 
                bot_response=response.text, response_time_ms=response_time,
                sources=sources_used
            )

        return {
            'success': True,
            'response': response.text,
            'sources': book_context,
            'response_time_ms': response_time
        }

    except Exception as e:
        error_msg = f"Error generating response: {str(e)}"
        if session_id:
            log_conversation(session_id, 'system', bot_response=error_msg)

        return {
            'success': False,
            'error': error_msg,
            'response': "عذراً، حدث خطأ في معالجة سؤالك. يرجى المحاولة مرة أخرى.",
            'response_time_ms': int((time.time() - start_time) * 1000)
        }

# Routes
@app.route('/')
def index():
    """Main page"""
    return render_template('index.html')

@app.route('/api/init-session', methods=['POST'])
def init_session():
    """Initialize a new conversation session"""
    data = request.json
    faculty_id = data.get('faculty_id')
    grade_id = data.get('grade_id')
    semester_id = data.get('semester_id')
    department_ids = data.get('department_ids', [])

    session_id = create_or_get_session(
        faculty_id=faculty_id, grade_id=grade_id, 
        semester_id=semester_id, department_ids=department_ids
    )

    return jsonify({'session_id': session_id})

@app.route('/api/chat', methods=['POST'])
def api_chat():
    """Handle chat messages"""
    data = request.json
    user_message = data.get('message')
    session_id = data.get('session_id')

    if not user_message or not session_id:
        return jsonify({'error': 'Message and session_id are required'}), 400

    # Log user message
    log_conversation(session_id, 'user', user_question=user_message)

    # Get AI response
    result = get_gemini_response(user_message, session_id=session_id)

    return jsonify(result)

@app.route('/api/upload-chat-file', methods=['POST'])
def upload_chat_file():
    """Handle file uploads in chat"""
    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400

    file = request.files['file']
    session_id = request.form.get('session_id')

    if not session_id:
        return jsonify({'error': 'Session ID required'}), 400

    if file.filename == '':
        return jsonify({'error': 'No file selected'}), 400

    if not file_processor.is_supported(file.filename):
        return jsonify({'error': 'Unsupported file type'}), 400

    try:
        # Save file
        filename = secure_filename(file.filename)
        unique_filename = f"{int(time.time())}_{filename}"
        file_path = os.path.join(CHAT_FILES_FOLDER, unique_filename)
        file.save(file_path)

        # Process file
        processing_result = file_processor.process_file(file_path)

        # Save to database
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute("""
            INSERT INTO chat_files 
            (session_id, filename, original_filename, file_path, file_type, 
             file_size, content_text, processing_status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (session_id, unique_filename, filename, file_path,
              os.path.splitext(filename)[1], os.path.getsize(file_path),
              processing_result.get('text', ''), 'completed'))

        conn.commit()
        conn.close()

        # Log file upload
        file_info = {
            'filename': filename,
            'type': processing_result.get('type', 'document'),
            'size': os.path.getsize(file_path)
        }

        log_conversation(session_id, 'file', file_info=file_info)

        return jsonify({
            'success': True,
            'filename': filename,
            'processing_result': processing_result
        })

    except Exception as e:
        return jsonify({'error': f'Error processing file: {str(e)}'}), 500

# Admin routes
@app.route('/api/admin/login', methods=['POST'])
def admin_login():
    """Admin login"""
    data = request.json
    username = data.get('username')
    password = data.get('password')

    if not username or not password:
        return jsonify({'error': 'Username and password required'}), 400

    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        password_hash = hashlib.sha256(password.encode()).hexdigest()

        cursor.execute("""
            SELECT id, username, role FROM admins 
            WHERE username = ? AND password_hash = ?
        """, (username, password_hash))

        admin = cursor.fetchone()

        # Log login attempt
        cursor.execute("""
            INSERT INTO login_attempts (ip_address, username, success, user_agent)
            VALUES (?, ?, ?, ?)
        """, (request.remote_addr, username, admin is not None, 
              request.headers.get('User-Agent')))

        if admin:
            # Update last login
            cursor.execute("""
                UPDATE admins SET last_login = CURRENT_TIMESTAMP WHERE id = ?
            """, (admin['id'],))

        conn.commit()
        conn.close()

        if admin:
            session['admin_id'] = admin['id']
            session['admin_username'] = admin['username']
            session['admin_role'] = admin['role']
            return jsonify({'success': True, 'role': admin['role']})
        else:
            return jsonify({'error': 'Invalid credentials'}), 401

    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/admin/logout', methods=['POST'])
def admin_logout():
    """Admin logout"""
    session.clear()
    return jsonify({'success': True})

def require_admin():
    """Check if user is logged in as admin"""
    return 'admin_id' in session

@app.route('/api/admin/upload-book', methods=['POST'])
def upload_book():
    """Upload book for processing (admin only)"""
    if not require_admin():
        return jsonify({'error': 'Admin access required'}), 403

    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400

    file = request.files['file']
    title = request.form.get('title')
    faculty_id = request.form.get('faculty_id')
    grade_id = request.form.get('grade_id')
    semester_id = request.form.get('semester_id')
    department_ids = request.form.getlist('department_ids')

    if not title or not faculty_id or not grade_id or not semester_id:
        return jsonify({'error': 'Title, faculty, grade, and semester are required'}), 400

    if file.filename == '':
        return jsonify({'error': 'No file selected'}), 400

    if not file_processor.is_supported(file.filename):
        return jsonify({'error': 'Unsupported file type'}), 400

    try:
        # Save file
        filename = secure_filename(file.filename)
        unique_filename = f"{int(time.time())}_{filename}"
        file_path = os.path.join(BOOKS_FOLDER, unique_filename)
        file.save(file_path)

        # Save to database
        conn = get_db_connection()
        cursor = conn.cursor()

        # Insert book
        cursor.execute("""
            INSERT INTO books 
            (title, filename, original_filename, file_path, file_size, file_type,
             processing_status, faculty_id, grade_id, semester_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (title, unique_filename, filename, file_path, 
              os.path.getsize(file_path), os.path.splitext(filename)[1],
              'pending', faculty_id, grade_id, semester_id))

        book_id = cursor.lastrowid

        # Link to departments
        for dept_id in department_ids:
            if dept_id:
                cursor.execute("""
                    INSERT OR IGNORE INTO book_departments (book_id, department_id)
                    VALUES (?, ?)
                """, (book_id, dept_id))

        conn.commit()
        conn.close()

        # Process file in background
        def process_book_async():
            try:
                processing_result = file_processor.process_file(file_path)

                conn = get_db_connection()
                cursor = conn.cursor()

                if 'error' in processing_result:
                    cursor.execute("""
                        UPDATE books 
                        SET processing_status = 'error', processing_error = ?
                        WHERE id = ?
                    """, (processing_result['error'], book_id))
                else:
                    cursor.execute("""
                        UPDATE books 
                        SET processing_status = 'completed', content_text = ?
                        WHERE id = ?
                    """, (processing_result.get('text', ''), book_id))

                conn.commit()
                conn.close()

            except Exception as e:
                conn = get_db_connection()
                cursor = conn.cursor()
                cursor.execute("""
                    UPDATE books 
                    SET processing_status = 'error', processing_error = ?
                    WHERE id = ?
                """, (str(e), book_id))
                conn.commit()
                conn.close()

        # Start background processing
        threading.Thread(target=process_book_async, daemon=True).start()

        return jsonify({
            'success': True,
            'message': 'Book uploaded successfully. Processing in background.',
            'book_id': book_id
        })

    except Exception as e:
        return jsonify({'error': f'Error uploading book: {str(e)}'}), 500

# Data API routes
@app.route('/api/faculties')
def get_faculties():
    """Get all faculties"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute("SELECT * FROM faculties ORDER BY name")
        faculties = [dict(row) for row in cursor.fetchall()]

        conn.close()
        return jsonify(faculties)

    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/faculties/<int:faculty_id>/departments')
def get_faculty_departments(faculty_id):
    """Get departments for a specific faculty"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute("""
            SELECT d.* FROM departments d
            JOIN faculty_departments fd ON d.id = fd.department_id
            WHERE fd.faculty_id = ?
            ORDER BY d.name
        """, (faculty_id,))

        departments = [dict(row) for row in cursor.fetchall()]

        conn.close()
        return jsonify(departments)

    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/grades')
def get_grades():
    """Get all grades"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute("SELECT * FROM grades ORDER BY id")
        grades = [dict(row) for row in cursor.fetchall()]

        conn.close()
        return jsonify(grades)

    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/semesters')
def get_semesters():
    """Get all semesters"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute("SELECT * FROM semesters ORDER BY id")
        semesters = [dict(row) for row in cursor.fetchall()]

        conn.close()
        return jsonify(semesters)

    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/admin/conversations')
def get_conversations():
    """Get conversation history (admin only)"""
    if not require_admin():
        return jsonify({'error': 'Admin access required'}), 403

    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # Get sessions with message counts
        cursor.execute("""
            SELECT cs.*, f.name as faculty_name, g.name as grade_name, s.name as semester_name,
                   COUNT(c.id) as total_messages
            FROM conversation_sessions cs
            LEFT JOIN faculties f ON cs.faculty_id = f.id
            LEFT JOIN grades g ON cs.grade_id = g.id  
            LEFT JOIN semesters s ON cs.semester_id = s.id
            LEFT JOIN conversations c ON cs.session_id = c.session_id
            GROUP BY cs.id
            ORDER BY cs.last_activity DESC
            LIMIT 50
        """)

        sessions = [dict(row) for row in cursor.fetchall()]

        conn.close()
        return jsonify(sessions)

    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/admin/conversations/<session_id>')
def get_session_messages(session_id):
    """Get messages for a specific session (admin only)"""
    if not require_admin():
        return jsonify({'error': 'Admin access required'}), 403

    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute("""
            SELECT * FROM conversations 
            WHERE session_id = ? 
            ORDER BY created_at ASC
        """, (session_id,))

        messages = [dict(row) for row in cursor.fetchall()]

        conn.close()
        return jsonify(messages)

    except Exception as e:
        return jsonify({'error': str(e)}), 500

if __name__ == '__main__':
    # Initialize database
    init_enhanced_database(DATABASE_PATH)
    insert_initial_enhanced_data(DATABASE_PATH)

    app.run(debug=True, host='0.0.0.0', port=5000)
