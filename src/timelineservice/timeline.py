"""Timeline API Blueprint Factory

Provides reusable Flask blueprint for timeline and audit trail API endpoints.
This module uses dependency injection to work independently of project-specific
implementations like resources.dbs or resources.logger.

Usage::

    from timelineservice import create_timeline_api
    from myproject.resources import process, logger
    
    # Create blueprint with your project's dependencies
    timeline_bp = create_timeline_api(
        db_process=process,
        logger_obj=logger,
        url_prefix='/api/timeline'
    )
    
    # Register with Flask app
    app.register_blueprint(timeline_bp)
"""

from flask import Blueprint, jsonify, g
from .history_timeline import DomainTimelineService, configure_runtime


def create_timeline_api(db_process, logger_obj, url_prefix='/api/timeline'):
    """
    Factory function to create a reusable timeline API blueprint.

    Args:
        db_process: Database query function with signature:
                   db_process(action, query, params, max_results)
                   Should return dict with 'data' key containing results
        logger_obj: Logger object with standard logging methods (error, warning, info, debug)
        url_prefix: URL prefix for the blueprint (default: '/api/timeline')

    Returns:
        Flask Blueprint with timeline API endpoints

    Endpoints:
        GET  /<doc_id>           - Get complete document timeline

    Example Response (GET /<doc_id>)::

        {
            "doc_id": 123,
            "request_guid": "DMO_REQUEST_...",
            "created_at": 1704067200000,
            "current_status": "PUBLISHED",
            "provider": "quadapollo-timeline",
            "status_timeline": [
                {
                    "status": "DOCUMENT_UPLOADED",
                    "timestamp": 1704067200000,
                    "created_by_user_id": "user123",
                    "created_by_display_name": "User Name",
                    "old_value": null,
                    "new_value": "DRAFT",
                    "details": {...}
                }
            ]
        }
    """
    timeline_bp = Blueprint(
        'timeline_api',
        __name__,
        url_prefix=url_prefix
    )

    # Wire injected dependencies into timeline core.
    configure_runtime(db_process=db_process, logger_obj=logger_obj)

    log = logger_obj.get_logger(__name__) if hasattr(
        logger_obj, 'get_logger') else logger_obj

    @timeline_bp.route('/<int:doc_id>', methods=['GET'])
    def get_document_timeline(doc_id):
        """
        Get the complete audit trail timeline for a document.

        Args:
            doc_id: Document ID

        Returns:
            JSON object with complete timeline including status history and metadata.

        Errors:
            401: Unauthorized (authentication required)
            400: Bad request (organization missing)
            500: Internal server error
        """
        try:
            current_user = getattr(g, 'user', None)
            if not current_user or not current_user.get('code'):
                return jsonify({'error': 'Authentication required'}), 401

            org_cd = current_user.get('tenant')
            if not org_cd:
                return jsonify({'error': 'Organization is required'}), 400

            # Get timeline using DomainTimelineService
            timeline = DomainTimelineService.get_document_timeline(
                doc_id, org_cd)

            response_payload = timeline if isinstance(timeline, dict) else {}

            return jsonify(response_payload), 200

        except Exception as e:
            log.error(
                f"Error retrieving document timeline (doc_id={doc_id}): {str(e)}",
                exc_info=True
            )
            return jsonify({'error': 'Internal server error'}), 500

    return timeline_bp
